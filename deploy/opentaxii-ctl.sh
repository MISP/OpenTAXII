#!/usr/bin/env bash
#
# opentaxii-ctl.sh - install, check, feed and remove an OpenTAXII (TAXII 2.1)
# server on one Debian/Ubuntu machine running systemd (LXC container or VM).
#
# Settings come from a configuration file: opentaxii-ctl.conf next to this
# script, $OPENTAXII_CTL_CONFIG, or -c FILE. Run "opentaxii-ctl.sh help".
#
# Every run writes a log file in LOG_DIR. When something fails, the script
# prints the step, the line and the command that failed, and a hint when the
# cause is recognised. "opentaxii-ctl.sh report" bundles logs and diagnostics
# with secrets redacted.
#
# Adding a command: write a cmd_NAME function (dashes in NAME become
# underscores) and add a line to usage().

set -Eeuo pipefail

readonly CTL_VERSION=0.1.0
readonly TAXII_MT='application/taxii+json;version=2.1'
# A page with no answer within HTTP_TIMEOUT, or HTTP 502, 503 or 504 from a
# proxy, is asked for again (same 'next' token) up to 5 times. These failures
# come and go: a server failing for a moment or restarting, a page the server
# was too slow to load, or a kept-alive connection a firewall dropped. The
# pause (seconds) before each retry depends on the failure:
# - HTTP 502 and 503, the server is down: SERVER_DOWN_PAUSES, about 15 minutes
#   in all, time for the server to restart;
# - HTTP 504 and no answer in time, the page was too slow: SLOW_PAGE_PAUSES.
#   The failed request itself waited minutes, so the retry can follow at once.
# Each retry also asks for 20% fewer objects (retry_limit), in case the page
# was too slow to load; the next page goes back to the full limit.
readonly SERVER_DOWN_PAUSES=(30 60 120 240 480)
readonly SLOW_PAGE_PAUSES=(0 2 4 8 16)
SCRIPT_PATH=$(readlink -f "${BASH_SOURCE[0]}")
readonly SCRIPT_PATH
readonly SCRIPT_DIR=${SCRIPT_PATH%/*}
readonly PROG=${0##*/}
# The Python environment next to the script, made by setup-env.sh: its Python
# runs the helpers, and its misp-cabby makes the TAXII requests.
readonly ENV_DIR=$SCRIPT_DIR/venv
readonly SETUP_ENV=$SCRIPT_DIR/setup-env.sh
if [[ -x $ENV_DIR/bin/python ]]; then
    PYTHON=$ENV_DIR/bin/python
else
    PYTHON=python3
fi
readonly PYTHON

CONFIG=""
VERBOSE=0
DEBUG=0
ASSUME_YES=0
COMMAND=""
STEP="start"
STEP_START=$SECONDS
START_SECONDS=$SECONDS
LOG=""
TMP=""
LOCKED=0
RESUME_HINT=""
SECRETS=()
QUERY=()
declare -A ROOT_URL=() COLLECTION_ID=() COLLECTION_URL=()
HTTP_CODE="" HTTP_TIME="" HTTP_UP="" HTTP_DOWN="" HTTP_ERR="" HTTP_CTYPE=""
FORCE_CURL=0
CLIENT_MODE=""
CLIENT_OK=""
FETCH_VIA=""
declare -A CLIENT_HTTP_WARNED=()
CHECK_FAILED=0

if [[ -t 2 && -z ${NO_COLOR:-} ]]; then
    C_RED=$'\e[31m' C_GREEN=$'\e[32m' C_YELLOW=$'\e[33m' C_BOLD=$'\e[1m'
    C_DIM=$'\e[2m' C_OFF=$'\e[0m'
else
    C_RED="" C_GREEN="" C_YELLOW="" C_BOLD="" C_DIM="" C_OFF=""
fi

# ---------------------------------------------------------------------------
# Output, logging and redaction
# ---------------------------------------------------------------------------

# Replace every configured secret in $1 with ***, and passwords in URLs
# (https://user:password@host, proxies included).
redact() {
    local text=$1 secret
    for secret in "${SECRETS[@]}"; do
        if (( ${#secret} >= 3 )); then
            text=${text//"$secret"/***}
        fi
    done
    while [[ $text =~ ://[^/:@[:space:]]+:([^*@/[:space:]][^@/[:space:]]*)@ ]]; do
        text=${text//":${BASH_REMATCH[1]}@"/:***@}
    done
    printf '%s' "$text"
}

# Same for standard input, plus Authorization headers and URL passwords.
redact_stream() {
    local text
    text=$(cat)
    redact "$text" | sed -E \
        -e 's/([Aa]uthorization:[[:space:]]*)([A-Za-z]+[[:space:]]+)?[^[:space:]]+/\1\2***/' \
        -e 's#(://[^/:@[:space:]]+:)[^@/[:space:]]+@#\1***@#g'
    printf '\n'
}

# _emit LEVEL COLOR MESSAGE: terminal (stderr) and log file.
_emit() {
    local level=$1 color=$2 msg
    msg=$(redact "$3")
    if [[ -n $LOG ]]; then
        printf '%(%F %T)T %-5s [%s] %s\n' -1 "$level" "$STEP" "$msg" >>"$LOG"
    fi
    printf '%s%(%T)T %-5s%s %s\n' "$color" -1 "$level" "$C_OFF" "$msg" >&2
}

info() { _emit INFO "" "$*"; }
ok() { _emit OK "$C_GREEN" "$*"; }
warn() { _emit WARN "$C_YELLOW" "$*"; }
err() { _emit ERROR "$C_RED" "$*"; }
hint() { _emit HINT "$C_YELLOW" "$*"; }
pass() { _emit PASS "$C_GREEN" "$*"; }

# fail MESSAGE [HINT...]: a failed check; the run goes on.
fail() {
    _emit FAIL "$C_RED" "$1"
    shift
    local h
    for h in "$@"; do
        if [[ -n $h ]]; then hint "$h"; fi
    done
    CHECK_FAILED=$((CHECK_FAILED + 1))
}

# detail MESSAGE: log file only (terminal too with -v).
detail() {
    local msg
    msg=$(redact "$*")
    if [[ -n $LOG ]]; then
        printf '%(%F %T)T       [%s] %s\n' -1 "$STEP" "$msg" >>"$LOG"
    fi
    if (( VERBOSE )); then
        printf '%s%s%s\n' "$C_DIM" "$msg" "$C_OFF" >&2
    fi
}

# detail_file FILE: copy a file into the log, indented and redacted.
detail_file() {
    if [[ -n $LOG && -s $1 ]]; then
        redact_stream <"$1" | sed -e '/^$/d' -e 's/^/    | /' >>"$LOG"
    fi
}

step() {
    if [[ $STEP != start ]]; then
        detail "step took $((SECONDS - STEP_START))s"
    fi
    STEP=$1
    STEP_START=$SECONDS
    _emit STEP "$C_BOLD" "== $1"
}

# die MESSAGE [HINT...]
die() {
    err "$1"
    shift
    local h
    for h in "$@"; do
        if [[ -n $h ]]; then hint "$h"; fi
    done
    exit 1
}

usage_error() {
    printf '%s: %s\nRun "%s help" for usage.\n' "$PROG" "$1" "$PROG" >&2
    exit 2
}

on_err() {
    local rc=$? i where=""
    for ((i = 1; i < ${#FUNCNAME[@]}; i++)); do
        where+="${where:+ < }${FUNCNAME[i]}:${BASH_LINENO[i - 1]}"
    done
    err "command failed with exit code $rc: $BASH_COMMAND"
    err "where: $where (function:line, innermost first)"
}

on_exit() {
    local rc=$?
    trap - ERR
    set +x
    if [[ -n $LOG ]]; then
        detail "step took $((SECONDS - STEP_START))s"
        if (( rc == 0 )); then
            _emit DONE "$C_GREEN" "$COMMAND finished in $((SECONDS - START_SECONDS))s"
        else
            if (( rc == 130 || rc == 143 )); then
                _emit FAIL "$C_RED" "$COMMAND interrupted in step '$STEP'"
            else
                _emit FAIL "$C_RED" "$COMMAND failed in step '$STEP' (exit $rc) after $((SECONDS - START_SECONDS))s"
            fi
            if [[ -n $RESUME_HINT ]]; then
                hint "resume with: $RESUME_HINT"
            fi
            printf '  log:     %s\n  support: %s report\n' "$LOG" "$0" >&2
        fi
    fi
    if [[ -n $TMP && -d $TMP ]]; then
        rm -rf -- "$TMP"
    fi
    exit "$rc"
}

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CONFIG_KEYS=(
    OPENTAXII_VERSION OPENTAXII_PACKAGE GUNICORN_PACKAGE EXTRA_PIP_PACKAGES
    TAXII_CLIENT
    INSTALL_DIR CONF_DIR DATA_DIR SERVICE_NAME SERVICE_USER
    DOMAIN LISTEN_ADDRESS LISTEN_PORT WORKERS TIMEOUT MAX_CONTENT_LENGTH
    TLS TLS_CERT TLS_KEY TLS_DAYS
    AUTH_SECRET TOKEN_TTL AUTH_DB_URL DATA_DB_URL SERVER_TITLE PUBLIC_DISCOVERY
    LOCAL_URL LOCAL_USER LOCAL_PASSWORD
    LOCAL_ROOT_ID LOCAL_ROOT_TITLE LOCAL_ROOT_DESCRIPTION LOCAL_ROOT_PUBLIC
    LOCAL_COLLECTION_ID LOCAL_COLLECTION_TITLE LOCAL_COLLECTION_DESCRIPTION
    LOCAL_COLLECTION_ALIAS LOCAL_COLLECTION_PUBLIC LOCAL_COLLECTION_PUBLIC_WRITE
    REMOTE_URL REMOTE_COLLECTION_ID REMOTE_COLLECTION_TITLE REMOTE_AUTH
    REMOTE_TOKEN REMOTE_USER REMOTE_PASSWORD REMOTE_CA REMOTE_INSECURE
    PAGE_LIMIT PUSH_BATCH HTTP_TIMEOUT SKIP_REFUSED STATE_DIR LOG_DIR LOG_KEEP BACKUP_DIR
)
readonly SECRET_KEYS=" AUTH_SECRET LOCAL_PASSWORD REMOTE_TOKEN REMOTE_PASSWORD "

set_defaults() {
    OPENTAXII_VERSION=1.0.0
    OPENTAXII_PACKAGE=""
    GUNICORN_PACKAGE="gunicorn>=23.0.0"
    EXTRA_PIP_PACKAGES=""
    TAXII_CLIENT=cabby
    INSTALL_DIR=/opt/opentaxii
    CONF_DIR=/etc/opentaxii
    DATA_DIR=/var/lib/opentaxii
    SERVICE_NAME=opentaxii
    SERVICE_USER=opentaxii
    DOMAIN=localhost
    LISTEN_ADDRESS=127.0.0.1
    LISTEN_PORT=9000
    WORKERS=2
    TIMEOUT=300
    MAX_CONTENT_LENGTH=209715200
    TLS=yes
    TLS_CERT=""
    TLS_KEY=""
    TLS_DAYS=825
    AUTH_SECRET=""
    TOKEN_TTL=3600
    AUTH_DB_URL=""
    DATA_DB_URL=""
    SERVER_TITLE="TAXII2 Server"
    PUBLIC_DISCOVERY=yes
    LOCAL_URL=""
    LOCAL_USER="admin"
    LOCAL_PASSWORD=""
    LOCAL_ROOT_ID=""
    LOCAL_ROOT_TITLE="Default"
    LOCAL_ROOT_DESCRIPTION=""
    LOCAL_ROOT_PUBLIC=no
    LOCAL_COLLECTION_ID=""
    LOCAL_COLLECTION_TITLE="Feed"
    LOCAL_COLLECTION_DESCRIPTION=""
    LOCAL_COLLECTION_ALIAS=""
    LOCAL_COLLECTION_PUBLIC=no
    LOCAL_COLLECTION_PUBLIC_WRITE=no
    REMOTE_URL=""
    REMOTE_COLLECTION_ID=""
    REMOTE_COLLECTION_TITLE=""
    REMOTE_AUTH=bearer
    REMOTE_TOKEN=""
    REMOTE_USER=""
    REMOTE_PASSWORD=""
    REMOTE_CA=""
    REMOTE_INSECURE=no
    PAGE_LIMIT=""
    PUSH_BATCH=500
    HTTP_TIMEOUT=300
    SKIP_REFUSED=no
    STATE_DIR=/var/lib/opentaxii-ctl
    LOG_DIR=/var/log/opentaxii-ctl
    LOG_KEEP=50
    BACKUP_DIR=/root
}

is_yes() {
    local value=${1,,}
    [[ $value =~ ^(yes|y|true|1|on)$ ]]
}

is_uuid() {
    [[ $1 =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]
}

# describe_secret VALUE: length and suspicious characters, never the value.
describe_secret() {
    local value=$1 notes=""
    if [[ -z $value ]]; then
        printf '(empty)'
        return 0
    fi
    if [[ $value =~ ^[[:space:]] || $value =~ [[:space:]]$ ]]; then notes+=", leading or trailing whitespace"; fi
    if [[ $value == *$'\r'* ]]; then notes+=", contains a carriage return"; fi
    if [[ $value =~ [^[:print:]] ]]; then notes+=", non-printable characters"; fi
    if [[ $value == change-me ]]; then notes+=", still the example value"; fi
    printf '*** (%d characters%s)' "${#value}" "$notes"
}

load_config() {
    local problems=() key value name
    if [[ -z $CONFIG ]]; then
        CONFIG=${OPENTAXII_CTL_CONFIG:-$SCRIPT_DIR/opentaxii-ctl.conf}
    fi
    if [[ ! -f $CONFIG ]]; then
        die "configuration file not found: $CONFIG" \
            "copy opentaxii-ctl.conf.example to $SCRIPT_DIR/opentaxii-ctl.conf and edit it, or pass -c FILE"
    fi
    CONFIG=$(readlink -f "$CONFIG")
    if grep -q $'\r' "$CONFIG"; then
        die "$CONFIG has Windows line endings: passwords would end with a hidden carriage return" \
            "fix with: sed -i 's/\\r\$//' $CONFIG"
    fi
    set_defaults
    # shellcheck source=/dev/null
    if ! source "$CONFIG"; then
        die "cannot read $CONFIG" "check its syntax with: bash -n $CONFIG"
    fi

    # Settings in the file that the script does not know: typos.
    while IFS= read -r name; do
        if [[ " ${CONFIG_KEYS[*]} " != *" $name "* ]]; then
            warn "unknown setting $name in $CONFIG (typo?)"
        fi
    done < <(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=.*/\2/p' "$CONFIG")

    # Derived values.
    OPENTAXII_PACKAGE=${OPENTAXII_PACKAGE:-https://github.com/MISP/OpenTAXII/releases/download/$OPENTAXII_VERSION/misp_opentaxii-$OPENTAXII_VERSION-py3-none-any.whl}
    if [[ $OPENTAXII_PACKAGE != *://* && $OPENTAXII_PACKAGE != /* && $OPENTAXII_PACKAGE == *.whl ]]; then
        OPENTAXII_PACKAGE=$SCRIPT_DIR/$OPENTAXII_PACKAGE
    fi
    VENV=$INSTALL_DIR/venv
    CLIENT_MODE=$TAXII_CLIENT
    if (( FORCE_CURL )); then CLIENT_MODE=curl; fi
    SERVER_YML=$CONF_DIR/opentaxii.yml
    UNIT_FILE=/etc/systemd/system/$SERVICE_NAME.service
    TLS_CERT=${TLS_CERT:-$CONF_DIR/tls/cert.pem}
    TLS_KEY=${TLS_KEY:-$CONF_DIR/tls/key.pem}
    AUTH_DB_URL=${AUTH_DB_URL:-sqlite:///$DATA_DIR/auth.db}
    DATA_DB_URL=${DATA_DB_URL:-sqlite:///$DATA_DIR/data.db}
    if [[ -z $LOCAL_URL ]]; then
        local scheme=http host=$LISTEN_ADDRESS
        if is_yes "$TLS"; then scheme=https; fi
        case $host in
            0.0.0.0 | '*' | '') host=127.0.0.1 ;;
            :: | '[::]') host='[::1]' ;;
            *:*) host="[$host]" ;;
        esac
        LOCAL_URL="$scheme://$host:$LISTEN_PORT"
    fi
    LOCAL_URL=${LOCAL_URL%/}
    if [[ -n $REMOTE_URL && $REMOTE_URL != */ ]]; then
        REMOTE_URL+=/
    fi

    # Validation: collect every problem, then stop once.
    for key in TLS PUBLIC_DISCOVERY LOCAL_ROOT_PUBLIC LOCAL_COLLECTION_PUBLIC \
        LOCAL_COLLECTION_PUBLIC_WRITE REMOTE_INSECURE SKIP_REFUSED; do
        value=${!key}
        value=${value,,}
        if [[ ! $value =~ ^(yes|y|true|1|on|no|n|false|0|off)$ ]]; then
            problems+=("$key must be yes or no, not '${!key}'")
        fi
    done
    for key in LISTEN_PORT WORKERS TIMEOUT MAX_CONTENT_LENGTH TLS_DAYS TOKEN_TTL \
        PUSH_BATCH HTTP_TIMEOUT LOG_KEEP; do
        if [[ ! ${!key} =~ ^[1-9][0-9]*$ ]]; then
            problems+=("$key must be a positive number, not '${!key}'")
        fi
    done
    if [[ -n $PAGE_LIMIT && ! $PAGE_LIMIT =~ ^[1-9][0-9]*$ ]]; then
        problems+=("PAGE_LIMIT must be empty or a positive number, not '$PAGE_LIMIT'")
    fi
    for key in LOCAL_ROOT_ID LOCAL_COLLECTION_ID; do
        if [[ -n ${!key} ]] && ! is_uuid "${!key}"; then
            problems+=("$key must be a UUID like 0b2f4c7e-8d1a-4e59-9c3b-5f6a7d8e9f01, not '${!key}'")
        fi
    done
    if [[ $REMOTE_COLLECTION_ID =~ [[:space:]/?#] ]]; then
        problems+=("REMOTE_COLLECTION_ID must be a bare collection ID, not '$REMOTE_COLLECTION_ID'")
    fi
    for key in INSTALL_DIR CONF_DIR DATA_DIR STATE_DIR LOG_DIR BACKUP_DIR; do
        if [[ ! ${!key} =~ ^/[A-Za-z0-9._/-]+$ ]]; then
            problems+=("$key must be an absolute path without spaces, not '${!key}'")
        fi
    done
    for key in SERVICE_NAME SERVICE_USER; do
        if [[ ! ${!key} =~ ^[a-z_][a-z0-9_-]*$ ]]; then
            problems+=("$key must be lowercase letters, digits, - or _, not '${!key}'")
        fi
    done
    case $TAXII_CLIENT in
        cabby | curl) ;;
        *) problems+=("TAXII_CLIENT must be cabby or curl, not '$TAXII_CLIENT'") ;;
    esac
    case $REMOTE_AUTH in
        bearer | basic | none) ;;
        *) problems+=("REMOTE_AUTH must be bearer, basic or none, not '$REMOTE_AUTH'") ;;
    esac
    if [[ -n $REMOTE_URL && ! $REMOTE_URL =~ ^https?:// ]]; then
        problems+=("REMOTE_URL must start with https:// or http://, not '$REMOTE_URL'")
    fi
    if [[ -n $REMOTE_CA && ! -r $REMOTE_CA ]]; then
        problems+=("REMOTE_CA file not readable: $REMOTE_CA")
    fi
    if (( ${#problems[@]} )); then
        for value in "${problems[@]}"; do
            err "config: $value"
        done
        die "fix $CONFIG and run again"
    fi

    for key in AUTH_SECRET LOCAL_PASSWORD REMOTE_TOKEN REMOTE_PASSWORD; do
        if [[ -n ${!key} ]]; then SECRETS+=("${!key}"); fi
    done
    # The token signing secret too: report shows opentaxii.yml, and traces
    # of earlier runs may hold it.
    value=$(server_secret)
    if [[ -n $value ]]; then SECRETS+=("$value"); fi
}

# The token signing secret in SERVER_YML; empty when it has none or cannot
# be read.
server_secret() {
    local secret=""
    if [[ -r $SERVER_YML ]]; then
        secret=$(sed -nE 's/^[[:space:]]*secret:[[:space:]]*"?([^"]*)"?[[:space:]]*$/\1/p' "$SERVER_YML" | head -n 1)
    fi
    if [[ $secret != __AUTH_SECRET__ ]]; then printf '%s' "$secret"; fi
}

print_config() {
    local key value
    printf '%-30s %s\n' "config file" "$CONFIG"
    for key in "${CONFIG_KEYS[@]}"; do
        value=${!key}
        if [[ $SECRET_KEYS == *" $key "* ]]; then
            value=$(describe_secret "$value")
        elif [[ $key == *_DB_URL ]]; then
            value=$(sed -E 's#(://[^/:@]+:)[^@/]+@#\1***@#' <<<"$value")
        fi
        printf '%-30s %s\n' "$key" "$value"
    done
    printf '%-30s %s\n' "(derived) VENV" "$VENV" "(derived) SERVER_YML" "$SERVER_YML" \
        "(derived) UNIT_FILE" "$UNIT_FILE" "(this run) TAXII requests" "$CLIENT_MODE"
}

# Problems that stop a side (local or remote) from being used; empty if none.
side_config_problem() {
    case $1 in
        local)
            if [[ -z $LOCAL_PASSWORD || $LOCAL_PASSWORD == change-me ]]; then
                echo "LOCAL_PASSWORD is not set in $CONFIG"
            fi
            ;;
        remote)
            if [[ -z $REMOTE_URL ]]; then
                echo "REMOTE_URL is not set in $CONFIG"
            elif [[ $REMOTE_URL == *example.* ]]; then
                echo "REMOTE_URL still has the example value in $CONFIG"
            elif [[ -z $REMOTE_COLLECTION_ID && -z $REMOTE_COLLECTION_TITLE ]]; then
                echo "set REMOTE_COLLECTION_ID (or REMOTE_COLLECTION_TITLE) in $CONFIG"
            elif [[ $REMOTE_AUTH == bearer && ( -z $REMOTE_TOKEN || $REMOTE_TOKEN == change-me ) ]]; then
                echo "REMOTE_AUTH=bearer but REMOTE_TOKEN is not set in $CONFIG"
            elif [[ $REMOTE_AUTH == basic && ( -z $REMOTE_USER || -z $REMOTE_PASSWORD ) ]]; then
                echo "REMOTE_AUTH=basic but REMOTE_USER or REMOTE_PASSWORD is not set in $CONFIG"
            fi
            ;;
    esac
}

need_side() {
    local problem
    problem=$(side_config_problem "$1")
    if [[ -n $problem ]]; then die "$problem"; fi
}

# ---------------------------------------------------------------------------
# Running things
# ---------------------------------------------------------------------------

need_root() {
    if (( EUID != 0 )); then
        usage_error "'$COMMAND' must run as root"
    fi
}

init_run() {
    local stamp old
    TMP=$(mktemp -d "${TMPDIR:-/tmp}/opentaxii-ctl.XXXXXX")
    if ! mkdir -p "$LOG_DIR" 2>/dev/null || [[ ! -w $LOG_DIR ]]; then
        LOG_DIR=${XDG_STATE_HOME:-$HOME/.local/state}/opentaxii-ctl
        if ! mkdir -p "$LOG_DIR" 2>/dev/null; then
            LOG_DIR=${TMPDIR:-/tmp}/opentaxii-ctl-$EUID
            mkdir -p "$LOG_DIR"
        fi
    fi
    chmod 0700 "$LOG_DIR"
    printf -v stamp '%(%Y%m%d-%H%M%S)T' -1
    LOG="$LOG_DIR/$stamp-$COMMAND.log"
    : >>"$LOG"
    chmod 0600 "$LOG"
    ln -sfn "${LOG##*/}" "$LOG_DIR/latest.log"
    # Keep the newest LOG_KEEP run logs (and their traces).
    while IFS= read -r old; do
        rm -f -- "$old" "${old%.log}.trace"
    done < <(ls -1t "$LOG_DIR"/*-*.log 2>/dev/null | tail -n +$((LOG_KEEP + 1)))

    {
        printf '# opentaxii-ctl %s, %s\n' "$CTL_VERSION" "$(sha256sum "$SCRIPT_PATH" 2>/dev/null | cut -c1-16)"
        printf '# command: %s\n' "$(redact "$PROG ${ORIGINAL_ARGS[*]}")"
        printf '# user: %s, host: %s, pwd: %s\n' "$(id -un)" "$(hostname)" "$PWD"
        printf '# system: %s, bash %s\n' "$(. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME" || uname -sr)" "$BASH_VERSION"
        print_config | sed 's/^/# /'
    } >>"$LOG"

    if (( DEBUG )); then
        exec {TRACE_FD}>>"${LOG%.log}.trace"
        chmod 0600 "${LOG%.log}.trace"
        BASH_XTRACEFD=$TRACE_FD
        PS4='+ ${EPOCHREALTIME} ${LINENO} ${FUNCNAME[0]:-main}: '
        info "debug trace: ${LOG%.log}.trace"
        set -x
    fi
    write_helpers
    write_curl_configs
    write_client_config
}

# lock: one install/removal at a time.
lock() {
    if (( LOCKED )); then return 0; fi
    local file=/run/lock/opentaxii-ctl.lock
    [[ -d /run/lock ]] || file=/tmp/opentaxii-ctl.lock
    exec {LOCK_FD}>"$file"
    if ! flock -n "$LOCK_FD"; then
        die "another opentaxii-ctl run holds $file" "wait for it, or check: ps aux | grep opentaxii-ctl"
    fi
    LOCKED=1
}

# confirm MESSAGE WORD: ask the user to type WORD (skipped with --yes).
confirm() {
    if (( ASSUME_YES )); then return 0; fi
    if [[ ! -t 0 ]]; then
        die "confirmation needed but there is no terminal" "rerun with --yes"
    fi
    local answer
    printf '%s\nType %s to continue: ' "$1" "$2" >&2
    read -r answer
    if [[ $answer != "$2" ]]; then
        die "cancelled"
    fi
}

# try_run COMMAND...: run an external command, output to the log (and the
# terminal with -v). Returns its exit code.
try_run() {
    local rc=0
    detail "\$ $(printf '%q ' "$@")"
    if (( VERBOSE )); then
        "$@" </dev/null 2>&1 | tee "$TMP/run.out" >&2 || rc=$?
    else
        "$@" </dev/null >"$TMP/run.out" 2>&1 || rc=$?
    fi
    detail_file "$TMP/run.out"
    detail "exit code $rc"
    return "$rc"
}

# run DESCRIPTION COMMAND...: like try_run, but stop with the end of the
# command output when it fails. Only for external commands, not functions.
run() {
    local desc=$1 rc=0
    shift
    info "$desc"
    try_run "$@" || rc=$?
    if (( rc != 0 )); then
        err "$desc: $1 exited with code $rc (line ${BASH_LINENO[0]}); end of its output:"
        tail -n 25 "$TMP/run.out" | redact_stream | sed -e '/^$/d' -e 's/^/    /' >&2
        exit 1
    fi
}

# safe_rm DIR: rm -rf, refusing paths that cannot be ours.
safe_rm() {
    local dir=${1%/}
    case $dir in
        '' | / | /etc | /var | /var/lib | /var/log | /opt | /usr | /usr/* | /root | /home | /bin | /sbin | /lib* | /boot | /srv | /tmp)
            die "refusing to delete '$1': check the paths in $CONFIG"
            ;;
    esac
    if [[ $dir != /*/* ]]; then
        die "refusing to delete '$1': not deep enough"
    fi
    if [[ -e $dir ]]; then
        rm -rf -- "$dir"
        ok "deleted $dir"
    fi
}

# install_file SOURCE TARGET OWNER GROUP MODE: install when different, back up
# the previous version, log the diff.
install_file() {
    local src=$1 dst=$2 backup
    if [[ -f $dst ]] && cmp -s "$src" "$dst"; then
        ok "$dst unchanged"
    else
        if [[ -f $dst ]]; then
            printf -v backup '%s.bak-%(%Y%m%d-%H%M%S)T' "$dst" -1
            cp -p "$dst" "$backup"
            diff -u "$backup" "$src" >"$TMP/diff" || true
            detail "changes in $dst:"
            detail_file "$TMP/diff"
            ok "$dst updated (previous version: $backup)"
        else
            ok "$dst created"
        fi
        install -o "$3" -g "$4" -m "$5" "$src" "$dst"
    fi
    chown "$3:$4" "$dst"
    chmod "$5" "$dst"
}

show_journal() {
    local lines=${1:-40}
    journalctl -u "$SERVICE_NAME" -n "$lines" --no-pager -o short-iso >"$TMP/journal" 2>&1 || true
    detail "last $lines lines of the $SERVICE_NAME journal:"
    detail_file "$TMP/journal"
    warn "last $lines lines of the $SERVICE_NAME journal:"
    redact_stream <"$TMP/journal" | sed -e '/^$/d' -e 's/^/    /' >&2
}

# secs SECONDS: 0.338519 -> 0.34s
secs() {
    local t=${1:-?}
    if [[ $t == *.* ]]; then
        local frac=${t#*.}
        printf '%s.%ss' "${t%%.*}" "${frac:0:2}"
    else
        printf '%ss' "$t"
    fi
}

human_size() {
    local n=${1%.*}
    n=${n:-0}
    if (( n >= 1048576 )); then
        printf '%d.%d MB' $((n / 1048576)) $(((n % 1048576) * 10 / 1048576))
    elif (( n >= 1024 )); then
        printf '%d KB' $((n / 1024))
    else
        printf '%d B' "$n"
    fi
}

# ---------------------------------------------------------------------------
# Python helpers (written to $TMP at start)
# ---------------------------------------------------------------------------

write_helpers() {
    # Client side, standard library only: parses TAXII responses. client.py
    # imports it for the timestamp and refused-objects helpers.
    cat >"$TMP/taxii.py" <<'PY'
import collections
import datetime
import email.utils
import json
import os
import re
import sys

UTC = datetime.timezone.utc
STAMP = re.compile(r"(\d{4}-\d\d-\d\d)(?:[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?)?(Z|[+-]\d\d:?\d\d)?$")
EPOCH = "1970-01-01T00:00:00.000000Z"
# Without X-TAXII-Date-Added-Last, the watermark is the server time of the
# first page minus this many seconds.
WATERMARK_MARGIN = 300


def load(path):
    with open(path, "rb") as stream:
        raw = stream.read()
    if not raw.strip():
        sys.exit("empty response body")
    try:
        return json.loads(raw)
    except ValueError as error:
        snippet = " ".join(raw[:300].decode("utf-8", "replace").split())
        sys.exit(f"response is not JSON ({error}): {snippet}")


def yes_no(value):
    return "yes" if value else "no"


def collection_line(item):
    return " ".join([
        str(item.get("id") or "-"),
        yes_no(item.get("can_read")),
        yes_no(item.get("can_write")),
        str(item.get("title") or ""),
    ])


def cmd_discovery(path):
    data = load(path)
    print(data.get("default") or "-")
    for root in data.get("api_roots") or []:
        print(root)


def cmd_apiroot(path):
    data = load(path)
    print(data.get("max_content_length") or "-", data.get("title") or "")


def cmd_collections(path):
    for item in load(path).get("collections") or []:
        print(collection_line(item))


def cmd_collection(path):
    print(collection_line(load(path)))


def cmd_find_collection(path, title):
    for item in load(path).get("collections") or []:
        if item.get("title") == title:
            print(item.get("id"))


def cmd_page(path, out):
    """Envelope page: write {"objects": [...]} to OUT, print a summary."""
    data = load(path)
    objects = data.get("objects") or []
    if not isinstance(objects, list):
        sys.exit('"objects" is not a list')
    with open(out, "w") as stream:
        json.dump({"objects": objects}, stream)
    types = collections.Counter(
        str(obj.get("type", "?")) for obj in objects if isinstance(obj, dict)
    )
    summary = ",".join(f"{name}={count}" for name, count in types.most_common(6))
    if len(types) > 6:
        summary += ",..."
    print(len(objects), yes_no(data.get("more")), summary or "-", data.get("next") or "-")


def cmd_status(path):
    data = load(path)
    print(
        data.get("status") or "-",
        int(data.get("success_count") or 0),
        int(data.get("failure_count") or 0),
        int(data.get("pending_count") or 0),
        data.get("id") or "-",
    )
    for failure in (data.get("failures") or [])[:20]:
        message = " ".join(str(failure.get("message") or "").split())
        print(failure.get("id") or "-", message[:300])


def cmd_error(path):
    with open(path, "rb") as stream:
        text = stream.read().decode("utf-8", "replace").strip()
    if not text:
        print("(empty body)")
        return
    try:
        data = json.loads(text)
    except ValueError:
        print(" ".join(text.split())[:300])
        return
    if isinstance(data, dict):
        parts = [
            " ".join(str(data[key]).split())
            for key in ("title", "description", "error_code", "message", "details")
            if data.get(key)
        ]
        if parts:
            print(" - ".join(parts)[:300])
            return
    print(json.dumps(data)[:500])


def cmd_first_id(path):
    objects = load(path).get("objects") or [{}]
    print(objects[0].get("id") or "-")


def iter_objects(value):
    if isinstance(value, list):
        for item in value:
            yield from iter_objects(item)
    elif isinstance(value, dict) and isinstance(value.get("objects"), list):
        yield from value["objects"]
    elif isinstance(value, dict) and "type" in value and "id" in value:
        yield value
    else:
        raise ValueError("found JSON that is neither a STIX object, a bundle nor an envelope")


def cmd_split(path, outdir, size):
    """JSON (envelope, bundle, object list) or JSON lines -> chunk files."""
    size = int(size)
    with open(path, "rb") as stream:
        raw = stream.read()
    try:
        documents = [json.loads(raw)]
    except ValueError:
        documents = []
        for number, line in enumerate(raw.splitlines(), 1):
            if line.strip():
                try:
                    documents.append(json.loads(line))
                except ValueError as error:
                    sys.exit(f"{path} line {number}: not JSON ({error})")
    try:
        objects = [obj for document in documents for obj in iter_objects(document)]
    except ValueError as error:
        sys.exit(f"{path}: {error}")
    os.makedirs(outdir, exist_ok=True)
    chunks = 0
    for start in range(0, len(objects), size):
        chunks += 1
        name = os.path.join(outdir, f"chunk-{chunks:06d}.json")
        with open(name, "w") as stream:
            json.dump({"objects": objects[start:start + size]}, stream)
    print(chunks, len(objects))


def parse_stamp(value):
    """RFC 3339 timestamp -> datetime in UTC; None when it is not one."""
    match = STAMP.match(str(value or "").strip())
    if not match:
        return None
    day, clock, fraction, zone = match.groups()
    stamp = datetime.datetime.strptime(f"{day}T{clock or '00:00:00'}", "%Y-%m-%dT%H:%M:%S")
    stamp = stamp.replace(microsecond=int((fraction or "0")[:6].ljust(6, "0")))
    offset = datetime.timedelta(0)
    if zone and zone != "Z":
        offset = datetime.timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]))
        if zone[0] == "-":
            offset = -offset
    return stamp.replace(tzinfo=datetime.timezone(offset)).astimezone(UTC)


def format_stamp(stamp):
    """The form OpenTAXII and misp-cabby use: six fraction digits and Z."""
    return stamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def version_key(value):
    """A version timestamp in the form OpenTAXII lists it."""
    stamp = parse_stamp(value)
    return format_stamp(stamp) if stamp else str(value)


def object_key(obj):
    """(id, version) as OpenTAXII stores an object: version is modified, else
    created, else 1970-01-01."""
    for field in ("modified", "created"):
        if field in obj:
            return str(obj.get("id")), version_key(obj[field])
    return str(obj.get("id")), EPOCH


class Refused:
    """Objects a collection refused, kept across runs: one line per object,
    id, version and the server's message, tab separated. A new version of a
    refused object is not in the index: it is pushed again."""

    def __init__(self, path):
        self.path = path
        self.entries = {}
        if path and os.path.exists(path):
            with open(path) as stream:
                for line in stream:
                    fields = line.rstrip("\n").split("\t")
                    if len(fields) >= 2:
                        self.entries[(fields[0], fields[1])] = fields[2] if len(fields) > 2 else ""

    def split(self, objects):
        """objects -> (objects to push, objects refused before)."""
        push, known = [], []
        for obj in objects:
            (known if object_key(obj) in self.entries else push).append(obj)
        return push, known

    def add(self, obj, message):
        key = object_key(obj)
        if not self.path or key in self.entries:
            return
        self.entries[key] = " ".join(str(message).split())
        with open(self.path, "a") as stream:
            stream.write("\t".join(key + (self.entries[key],)) + "\n")

    def record(self, objects, status):
        """After a 2xx answer: the objects the status lists as failures join
        the index, the others leave it."""
        failures = {str(item.get("id")): item.get("message", "")
                    for item in status.get("failures") or [] if isinstance(item, dict)}
        for obj in objects:
            if str(obj.get("id")) in failures:
                self.add(obj, failures[str(obj.get("id"))])
        self.forget([obj for obj in objects if str(obj.get("id")) not in failures])

    def forget(self, objects):
        """Accepted objects leave the index. Returns how many did."""
        gone = {key for key in map(object_key, objects) if key in self.entries}
        if not gone:
            return 0
        for key in gone:
            del self.entries[key]
        with open(self.path + ".tmp", "w") as stream:
            for key, message in self.entries.items():
                stream.write("\t".join(key + (message,)) + "\n")
        os.replace(self.path + ".tmp", self.path)
        return len(gone)


def envelope_objects(path):
    with open(path) as stream:
        return json.load(stream).get("objects") or []


def cmd_refused_skip(index, envelope):
    """Drop from ENVELOPE (rewritten) the objects INDEX lists. Prints the
    number of objects dropped and kept."""
    push, known = Refused(index).split(envelope_objects(envelope))
    with open(envelope, "w") as stream:
        json.dump({"objects": push}, stream)
    print(len(known), len(push))


def cmd_refused_add(index, envelope, message):
    refused = Refused(index)
    for obj in envelope_objects(envelope):
        refused.add(obj, message)


def cmd_refused_record(index, status, *envelopes):
    """After a 2xx answer to ENVELOPES: Refused.record with the TAXII status
    in STATUS ("-": none)."""
    try:
        with open(status) as stream:
            answer = json.load(stream)
    except (OSError, ValueError):
        answer = {}
    objects = [obj for path in envelopes for obj in envelope_objects(path)]
    Refused(index).record(objects, answer if isinstance(answer, dict) else {})


def cmd_stamp(value):
    """Normalise a timestamp, exit 1 when VALUE is not one."""
    stamp = parse_stamp(value)
    if stamp is None:
        sys.exit(1)
    print(format_stamp(stamp))


def cmd_watermark(base, count, date, *stamps):
    """Where the next sync starts: the latest X-TAXII-Date-Added-Last of the
    run; when objects came without that header, the server Date of the first
    page minus WATERMARK_MARGIN. Never earlier than BASE ("-": none)."""
    seen = [stamp for stamp in map(parse_stamp, stamps) if stamp]
    candidates = [parse_stamp(base)] + seen
    if not seen and int(count) > 0 and date != "-":
        try:
            served = email.utils.parsedate_to_datetime(date)
        except (TypeError, ValueError):
            served = None
        if served is not None:
            if served.tzinfo is None:
                served = served.replace(tzinfo=UTC)
            candidates.append(served - datetime.timedelta(seconds=WATERMARK_MARGIN))
    candidates = [stamp for stamp in candidates if stamp]
    print(format_stamp(max(candidates)) if candidates else "")


def cmd_client_config(out):
    """Configuration of client.py, from OTC_* environment variables."""
    env = os.environ
    local_url = env["OTC_LOCAL_URL"].rstrip("/")
    local_ca = env.get("OTC_LOCAL_CA") or None
    remote = {
        "discovery": env.get("OTC_REMOTE_URL") or "",
        "ca": env.get("OTC_REMOTE_CA") or None,
        "insecure": env.get("OTC_REMOTE_INSECURE") == "yes",
    }
    if env.get("OTC_REMOTE_AUTH") == "bearer":
        remote["headers"] = {"Authorization": "Bearer " + env.get("OTC_REMOTE_TOKEN", "")}
    elif env.get("OTC_REMOTE_AUTH") == "basic":
        remote["username"] = env.get("OTC_REMOTE_USER", "")
        remote["password"] = env.get("OTC_REMOTE_PASSWORD", "")
    config = {
        "timeout": int(env.get("OTC_TIMEOUT") or 300),
        "error_file": env["OTC_ERROR_FILE"],
        "sides": {
            "local": {
                "discovery": local_url + "/taxii2/",
                "username": env.get("OTC_LOCAL_USER", ""),
                "password": env.get("OTC_LOCAL_PASSWORD", ""),
                "ca": local_ca,
            },
            "local-anon": {"discovery": local_url + "/taxii2/", "ca": local_ca},
            "remote": remote,
        },
    }
    descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(config, stream)


def cmd_client_error(path):
    """The failed request described by client.py, one field per line."""
    record = load(path)
    for key in ("side", "op", "method", "url", "exception", "message", "status",
                "content_type", "server_message", "collection_url"):
        value = record.get(key)
        print(" ".join(str(value).split()) if value not in (None, "") else "-")


def cmd_sqlite_backup(source, target):
    import sqlite3
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    src.backup(dst)
    dst.close()
    src.close()


COMMANDS = {
    name[4:].replace("_", "-"): func
    for name, func in list(globals().items())
    if name.startswith("cmd_")
}

if __name__ == "__main__":
    COMMANDS[sys.argv[1]](*sys.argv[2:])
PY

    # TAXII client: misp-cabby's Client21, run with the client virtualenv.
    cat >"$TMP/client.py" <<'PY'
"""TAXII 2.1 requests for opentaxii-ctl.sh, made with misp-cabby (cabby.client21).

client.py CONFIG get SIDE KIND ROOT_URL [COLLECTION_ID]
    One resource as JSON on stdout. KIND: discovery, apiroot, collections,
    collection, objects1 (first page of one object).
client.py CONFIG transfer [options]
    Pages from a collection to another collection or a file, or a file to a
    collection. Progress goes to stdout as events, one per line, fields
    separated by \x1f: INFO/OK/WARN/DETAIL text, RESUME args, CONTINUE args,
    TOTALS pages read ok failed pending skipped present, REJECTS file,
    WATERMARK newest-date-added first-page-date (after reading every page),
    ERROR, END.

When a request fails, the failed request is described as JSON in the
config's error_file and the exit code is 3: the caller replays the request
with curl to get the transport details.
"""
import argparse
import collections
import glob
import json
import os
import shlex
import sys
import time
from urllib.parse import quote

import requests
from cabby.client21 import Client21
from cabby.exceptions import InvalidResponseError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import taxii  # noqa: E402  (taxii.py next to this file)

FAILURES = (requests.RequestException, InvalidResponseError, ValueError, OSError)
SEP = "\x1f"
CONFIG = {}
EVENTS = False
LAST = {}
SESSIONS = []
# See SERVER_DOWN_PAUSES, SLOW_PAGE_PAUSES and retry_limit in the script.
SERVER_DOWN_PAUSES = (30, 60, 120, 240, 480)
SLOW_PAGE_PAUSES = (0, 2, 4, 8, 16)
PAGE_RETRIES = len(SERVER_DOWN_PAUSES)
PROXY_ERRORS = {502: "bad gateway", 503: "service unavailable", 504: "gateway timeout"}
# Characters of match[id] values per manifest request: gunicorn refuses
# request lines over 4094 bytes.
PRECHECK_URL_BUDGET = 3000


def clean(value):
    return " ".join(str(value).split())


def emit(kind, *fields):
    if EVENTS:
        print(SEP.join([kind] + [clean(f) for f in fields]), flush=True)
    elif kind in ("INFO", "OK", "WARN", "DETAIL"):
        print(clean(fields[0]), file=sys.stderr)


def size(count):
    if count >= 1048576:
        return f"{count / 1048576:.1f} MB"
    if count >= 1024:
        return f"{count // 1024} KB"
    return f"{count} B"


def secs(seconds):
    return f"{seconds:.2f}s"


def remember(response, *args, **kwargs):
    """requests hook: keep the last response, log each request."""
    request = response.request
    LAST.update(
        url=request.url,
        status=response.status_code,
        content_type=response.headers.get("Content-Type", ""),
        size=len(response.content),
        headers=response.headers,
    )
    url = request.url if len(request.url) <= 300 else f"{request.url[:200]}... ({len(request.url)} characters)"
    emit("DETAIL", f"cabby: {request.method} {url} -> HTTP {response.status_code} "
                   f"in {secs(response.elapsed.total_seconds())} ({size(LAST['size'])})")


def server_message(response):
    try:
        data = response.json()
    except ValueError:
        return clean(response.text)[:300] or "(empty body)"
    if isinstance(data, dict):
        parts = [clean(data[key]) for key in ("title", "description", "error_code", "message", "details")
                 if data.get(key)]
        if parts:
            return " - ".join(parts)[:300]
    return clean(json.dumps(data))[:300]


def fail(exc, side, op, method, url, collection_url=None):
    """Describe the failed request for the caller, then exit 3."""
    response = getattr(exc, "response", None)
    request = getattr(exc, "request", None)
    record = {
        "side": side,
        "op": op,
        "method": method,
        "url": getattr(request, "url", None) or url,
        "exception": type(exc).__name__,
        "message": clean(exc)[:1000],
        "collection_url": collection_url,
    }
    if response is not None:
        record.update(status=response.status_code,
                      content_type=response.headers.get("Content-Type", ""),
                      server_message=server_message(response))
    elif isinstance(exc, InvalidResponseError) and LAST:
        # The answer arrived but broke a TAXII rule: the hook saw it.
        record.update(url=LAST["url"], status=LAST["status"], content_type=LAST["content_type"])
    with open(CONFIG["error_file"], "w") as stream:
        json.dump(record, stream)
    emit("ERROR", op)
    sys.exit(3)


def client_for(side):
    conf = CONFIG["sides"][side]
    client = Client21(conf["discovery"], headers=conf.get("headers") or None,
                      timeout=CONFIG["timeout"])
    client.set_auth(username=conf.get("username"), password=conf.get("password"),
                    ca_cert=conf.get("ca") or None)
    if conf.get("insecure"):
        import urllib3
        urllib3.disable_warnings()
        client.session.verify = False
    client.session.hooks["response"].append(remember)
    SESSIONS.append(client.session)
    return client


def api_root(side, root_url, op):
    try:
        return client_for(side).api_root(root_url)
    except FAILURES as exc:
        fail(exc, side, op, "GET", root_url)


def cmd_get(side, kind, root_url="", collection_id=""):
    url = root_url
    try:
        if kind == "discovery":
            client = client_for(side)
            url = client.discovery_url
            data = client.discover()
        else:
            root = client_for(side).api_root(root_url)
            if kind == "apiroot":
                data = root.info()
            elif kind == "collections":
                url = root_url + "collections/"
                data = root.get_collections()
            elif kind == "collection":
                url = f"{root_url}collections/{collection_id}/"
                data = root.get_collection(collection_id)
            elif kind == "objects1":
                url = f"{root_url}collections/{collection_id}/objects/?limit=1"
                data = next(iter(root.object_pages(collection_id, limit=1)))
            else:
                sys.exit(f"unknown resource {kind}")
    except FAILURES as exc:
        fail(exc, side, f"get {kind}", "GET", url)
    json.dump(data, sys.stdout)


class Stats:
    def __init__(self):
        self.pages = self.read = self.ok = self.failed = self.pending = 0
        self.skipped = self.present = 0

    def emit(self):
        emit("TOTALS", self.pages, self.read, self.ok, self.failed, self.pending,
             self.skipped, self.present)


def id_batches(ids):
    """Split IDs into match[id] lists that keep the request line short."""
    batch, length = [], 0
    for value in ids:
        cost = len(quote(value, safe="")) + 3  # and the %2C separator
        if batch and length + cost > PRECHECK_URL_BUDGET:
            yield batch
            batch, length = [], 0
        batch.append(value)
        length += cost
    if batch:
        yield batch


class Target:
    """A collection that receives objects."""

    def __init__(self, side, root_url, collection_id, args):
        self.side = side
        self.collection_id = collection_id
        self.url = f"{root_url}collections/{collection_id}/"
        self.root = api_root(side, root_url, f"connect to {side}")
        self.strict = args.strict
        self.rejects = args.rejects
        self.refused = taxii.Refused(args.refused)
        self.skip_refused = args.skip_refused
        self.precheck = args.precheck

    def _add(self, objects):
        return self.root.add_objects(self.collection_id, {"objects": objects})

    def push(self, objects, label, stats):
        if self.skip_refused:
            objects, known = self.refused.split(objects)
            if known:
                stats.skipped += len(known)
                emit("INFO", f"{label}: skipped {len(known)} objects {self.side} refused in an earlier run")
        if self.precheck and objects:
            objects = self.drop_present(objects, label, stats)
        if not objects:
            return
        started = time.monotonic()
        try:
            status = self._add(objects)
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            if code in (400, 422) and not self.strict:
                emit("WARN", f"{label}: {self.side} refused the page with HTTP {code}: "
                             f"{server_message(exc.response)}")
                self.isolate(objects, label, stats)
                return
            fail(exc, self.side, f"{label}: push to {self.side}", "POST", self.url + "objects/", self.url)
        except FAILURES as exc:
            fail(exc, self.side, f"{label}: push to {self.side}", "POST", self.url + "objects/", self.url)
        self.refused.record(objects, status)
        self.report(status, label, stats, time.monotonic() - started)

    def drop_present(self, objects, label, stats):
        """--precheck: leave out the (id, version) pairs the manifest of the
        collection already lists."""
        started = time.monotonic()
        present = set()
        try:
            for batch in id_batches(sorted({str(obj.get("id")) for obj in objects})):
                for page in self.root.manifest_pages(self.collection_id,
                                                     match={"id": batch, "version": "all"}):
                    for entry in page.get("objects") or []:
                        present.add((entry.get("id"), taxii.version_key(entry.get("version"))))
        except requests.HTTPError as exc:
            emit("WARN", f"{label}: pre-check: {self.side} answered HTTP {exc.response.status_code} "
                         f"to the manifest request: pushing without pre-check from now on")
            self.precheck = False
            return objects
        except FAILURES as exc:
            fail(exc, self.side, f"{label}: pre-check on {self.side}", "GET", self.url + "manifest/", self.url)
        push = [obj for obj in objects if taxii.object_key(obj) not in present]
        stats.present += len(objects) - len(push)
        emit("INFO", f"{label}: pre-check: {len(objects) - len(push)} of {len(objects)} objects "
                     f"already in {self.side} ({secs(time.monotonic() - started)})")
        return push

    def report(self, status, label, stats, seconds):
        accepted = int(status.get("success_count") or 0)
        refused = int(status.get("failure_count") or 0)
        pending = int(status.get("pending_count") or 0)
        stats.ok += accepted
        stats.failed += refused
        stats.pending += pending
        line = (f"{label}: {self.side} accepted {accepted}, refused {refused}, pending {pending} "
                f"(status {status.get('status', '?')}, {secs(seconds)})")
        if refused:
            emit("WARN", line)
            for failure in (status.get("failures") or [])[:20]:
                emit("WARN", f"  refused {failure.get('id', '?')}: {failure.get('message', '')}")
        else:
            emit("OK", line)
        emit("DETAIL", f"{label}: status id {status.get('id', '-')}")

    def isolate(self, objects, label, stats):
        """The server refused the whole page: find the invalid objects."""
        emit("WARN", f"{label}: retrying its {len(objects)} objects one by one to find the invalid ones")
        accepted = refused = 0
        for obj in objects:
            try:
                status = self._add([obj])
            except requests.HTTPError as exc:
                if exc.response is None or exc.response.status_code not in (400, 422):
                    fail(exc, self.side, f"{label}: push of one object to {self.side}", "POST",
                         self.url + "objects/", self.url)
                refused += 1
                stats.failed += 1
                message = server_message(exc.response)
                emit("WARN", f"  refused {obj.get('id', '?')}: {message}")
                with open(self.rejects, "a") as stream:
                    stream.write(json.dumps({"objects": [obj]}) + "\n")
                emit("REJECTS", self.rejects)
                self.refused.add(obj, message)
                continue
            except FAILURES as exc:
                fail(exc, self.side, f"{label}: push of one object to {self.side}", "POST",
                     self.url + "objects/", self.url)
            self.refused.record([obj], status)
            accepted += int(status.get("success_count") or 0)
            stats.ok += int(status.get("success_count") or 0)
            stats.pending += int(status.get("pending_count") or 0)
        emit("WARN", f"{label}: {self.side} accepted {accepted}, refused {refused} (saved to {self.rejects})")


def retry_limit(limit, retry):
    """The page size for RETRY (0: first try) of a page of LIMIT objects: LIMIT
    less 20% of it (rounded up) per retry, never under 10% of it (rounded up,
    so at least 1): 100 gives 80, 60, 40, 20, 10. None (the server's default)
    stays None."""
    if not limit:
        return limit
    return max((limit + 9) // 10, limit - retry * ((limit + 4) // 5))


def retry_reason(exc):
    """What makes EXC a failure worth asking again for, and the pauses
    before the retries (SERVER_DOWN_PAUSES or SLOW_PAGE_PAUSES); "" if not."""
    if isinstance(exc, requests.ReadTimeout):
        return f"no answer within {CONFIG['timeout']}s", SLOW_PAGE_PAUSES
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.HTTPError) and response is not None and response.status_code in PROXY_ERRORS:
        code = response.status_code
        return f"HTTP {code} ({PROXY_ERRORS[code]})", SLOW_PAGE_PAUSES if code == 504 else SERVER_DOWN_PAUSES
    return "", ()


def pull(args, target, out, stats):
    op_url = f"{args.src_root}collections/{args.src_collection}/objects/"
    root = api_root(args.src, args.src_root, f"connect to {args.src}")
    match = {}
    for item in args.match:
        field, _, value = item.partition("=")
        match.setdefault(field, []).append(value)

    def object_pages(token, limit=None):
        # The script passes --added-after normalised by taxii.py stamp: the
        # exact form misp-cabby accepts. LIMIT: a page retry's smaller limit.
        return root.object_pages(args.src_collection, limit=limit or args.limit, match=match or None,
                                 next_token=token, added_after=args.added_after or None)

    token = args.next
    pages = object_pages(token)
    number = retries = 0
    warned = False
    complete = False
    newest = first_date = None
    while True:
        emit("RESUME", f"--next {shlex.quote(token)}" if token else "")
        started = time.monotonic()
        try:
            page = next(pages)
        except StopIteration:
            complete = True
            break
        except FAILURES as exc:
            why, pauses = retry_reason(exc)
            # Without a 'next' token, only the first page can be asked for again.
            if why and retries < PAGE_RETRIES and (token or not number):
                pause = pauses[retries]
                retries += 1
                limit = retry_limit(args.limit, retries)
                when = f"in {pause}s" if pause else "now"
                smaller = f" with limit {limit}" if limit else ""
                emit("WARN", f"page {number + 1}: {why} from {args.src}: asking again {when}{smaller} "
                             f"({retries}/{PAGE_RETRIES})")
                time.sleep(pause)
                # On new connections: the timeout may come from a dead kept-alive one.
                for session in SESSIONS:
                    session.close()
                pages = object_pages(token, limit)
                continue
            fail(exc, args.src, f"page {number + 1}: read from {args.src}", "GET", op_url)
        number += 1
        if retries and page.get("more") and page.get("next"):
            # misp-cabby keeps the retry's smaller limit for the pages after:
            # go on from this page's token with the full limit. (A server
            # paging without 'next' keeps it: only its first page is retried.)
            pages = object_pages(page["next"])
        retries = 0
        headers = LAST.get("headers") or {}
        stamp = taxii.parse_stamp(headers.get("X-TAXII-Date-Added-Last"))
        if stamp and (newest is None or stamp > newest):
            newest = stamp
        if first_date is None:
            first_date = headers.get("Date") or "-"
        objects = page.get("objects") or []
        stats.pages = number
        stats.read += len(objects)
        types = collections.Counter(str(o.get("type", "?")) for o in objects if isinstance(o, dict))
        summary = ",".join(f"{name}={count}" for name, count in types.most_common(6))
        if len(types) > 6:
            summary += ",..."
        emit("INFO", f"page {number}: {len(objects)} objects from {args.src} in "
                     f"{secs(time.monotonic() - started)} ({size(LAST.get('size', 0))})"
                     + (f": {summary}" if summary else ""))
        emit("DETAIL", f"page {number}: more={page.get('more')} next={page.get('next')}")
        if objects:
            if target is not None:
                target.push(objects, f"page {number}", stats)
            else:
                out.write(json.dumps({"objects": objects}) + "\n")
                out.flush()
        stats.emit()
        if not page.get("more"):
            complete = True
            break
        token = page.get("next") or None
        if token is None and not warned:
            warned = True
            emit("WARN", f"the {args.src} server pages with X-TAXII-Date-Added-Last instead of 'next': "
                         "an interrupted run cannot resume from the failed page")
        if args.max_pages and number >= args.max_pages:
            emit("INFO", f"stopping after {number} pages (--max-pages)")
            if token:
                emit("CONTINUE", f"--next {shlex.quote(token)}")
            break
    if complete:
        emit("WATERMARK", taxii.format_stamp(newest) if newest else "-", first_date or "-")


def push_chunks(args, target, stats):
    chunks = sorted(glob.glob(os.path.join(args.chunks, "chunk-*.json")))
    for number, path in enumerate(chunks, 1):
        if number < args.start:
            continue
        emit("RESUME", f"--start {number}")
        with open(path) as stream:
            objects = json.load(stream)["objects"]
        stats.pages = number
        stats.read += len(objects)
        target.push(objects, f"batch {number}/{len(chunks)}", stats)
        stats.emit()


def cmd_transfer(*argv):
    global EVENTS
    EVENTS = True
    parser = argparse.ArgumentParser(prog="client.py transfer")
    parser.add_argument("--src")
    parser.add_argument("--src-root")
    parser.add_argument("--src-collection")
    parser.add_argument("--dst")
    parser.add_argument("--dst-root")
    parser.add_argument("--dst-collection")
    parser.add_argument("--out")
    parser.add_argument("--out-fd", type=int)
    parser.add_argument("--chunks")
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--added-after")
    parser.add_argument("--match", action="append", default=[])
    parser.add_argument("--next")
    parser.add_argument("--max-pages", type=int, default=0)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--rejects")
    parser.add_argument("--refused")
    parser.add_argument("--skip-refused", action="store_true")
    parser.add_argument("--precheck", action="store_true")
    args = parser.parse_args(argv)
    stats = Stats()
    target = None
    if args.dst:
        target = Target(args.dst, args.dst_root, args.dst_collection, args)
    if args.chunks:
        push_chunks(args, target, stats)
    else:
        out = None
        if args.out_fd is not None:
            out = os.fdopen(args.out_fd, "w")
        elif args.out:
            out = open(args.out, "a")
        pull(args, target, out, stats)
        if out is not None:
            out.close()
    stats.emit()
    emit("RESUME", "")
    emit("END")


def main():
    with open(sys.argv[1]) as stream:
        CONFIG.update(json.load(stream))
    command, args = sys.argv[2], sys.argv[3:]
    if command == "get":
        cmd_get(*args)
    elif command == "transfer":
        cmd_transfer(*args)
    else:
        sys.exit(f"unknown command {command}")


if __name__ == "__main__":
    main()
PY

    # Server side: runs with the OpenTAXII virtualenv as the service user.
    cat >"$TMP/server.py" <<'PY'
import os
import sys
import uuid


def flag(value):
    return str(value).lower() in ("yes", "y", "true", "1", "on")


def yes_no(value):
    return "yes" if value else "no"


def main(command, *args):
    from opentaxii.cli import app
    from opentaxii.persistence.sqldb import taxii2models
    from sqlalchemy import func

    server = app.taxii_server
    if server.servers.taxii2 is None:
        sys.exit("TAXII 2 is disabled in the server configuration")
    api = server.servers.taxii2.persistence.api
    session = api.db.session
    password = os.environ.get("OTCTL_PASSWORD", "")

    def object_counts():
        model = taxii2models.STIXObject
        query = session.query(model.collection_id, func.count()).group_by(model.collection_id)
        return {str(collection_id): count for collection_id, count in query.all()}

    with app.app_context():
        if command == "auth-check":
            (username,) = args
            names = sorted(account.username for account in server.auth.get_accounts())
            print("accounts", ",".join(names) or "-")
            if username not in names:
                print("password no-account")
            elif server.auth.authenticate(username, password):
                print("password ok")
            else:
                print("password wrong")

        elif command == "account-ensure":
            (username,) = args
            if not password:
                sys.exit("empty password")
            account = next(
                (a for a in server.auth.get_accounts() if a.username == username), None
            )
            if account is None:
                server.auth.api.create_account(
                    username=username, password=password, is_admin=True
                )
                print("created")
                return
            changes = []
            if not server.auth.authenticate(username, password):
                changes.append("password")
            if not account.is_admin:
                account.is_admin = True
                changes.append("admin")
            if changes:
                server.auth.api.update_account(
                    account, password if "password" in changes else None
                )
                print("updated", ",".join(changes))
            else:
                print("unchanged")

        elif command == "roots":
            for root in api.get_api_roots():
                print(root.id, yes_no(root.default), yes_no(root.is_public), root.title)

        elif command == "root-ensure":
            root_id, title, description, public = args
            roots = api.get_api_roots()
            if root_id:
                root = api.get_api_root(uuid.UUID(root_id))
                if root is not None:
                    print(root.id, "exists", yes_no(root.default))
                    return
                default = not any(r.default for r in roots)
            else:
                defaults = [r for r in roots if r.default]
                if defaults:
                    print(defaults[0].id, "exists", "yes")
                    return
                root_id, default = None, True
            root = api.add_api_root(
                title=title,
                description=description or None,
                default=default,
                is_public=flag(public),
                api_root_id=root_id,
            )
            print(root.id, "created", yes_no(default))

        elif command == "collections":
            (root_id,) = args
            counts = object_counts()
            for collection in api.get_collections(uuid.UUID(root_id)):
                print(
                    collection.id,
                    counts.get(str(collection.id), 0),
                    yes_no(collection.is_public),
                    yes_no(collection.is_public_write),
                    collection.title,
                )

        elif command in ("collection-ensure", "collection-add"):
            root_id, collection_id, title, description, alias, public, public_write = args
            root_uuid = uuid.UUID(root_id)
            if api.get_api_root(root_uuid) is None:
                sys.exit(f"API root {root_id} does not exist")
            if command == "collection-ensure":
                if collection_id:
                    existing = api.get_collection(root_uuid, collection_id)
                    if existing is not None:
                        print(existing.id, "exists", existing.title)
                        return
                else:
                    matches = [c for c in api.get_collections(root_uuid) if c.title == title]
                    if len(matches) > 1:
                        sys.exit(
                            f"{len(matches)} collections are titled {title!r}: "
                            "set LOCAL_COLLECTION_ID to the one to use"
                        )
                    if matches:
                        print(matches[0].id, "exists", title)
                        return
            if not title:
                sys.exit("a title is needed to create a collection")
            if collection_id:
                model = taxii2models.Collection
                other = session.query(model).filter(
                    model.id == uuid.UUID(collection_id)
                ).one_or_none()
                if other is not None:
                    sys.exit(
                        f"collection {collection_id} already exists in API root {other.api_root_id}"
                    )
                obj = model(
                    id=uuid.UUID(collection_id),
                    api_root_id=root_uuid,
                    title=title,
                    description=description or None,
                    alias=alias or None,
                    is_public=flag(public),
                    is_public_write=flag(public_write),
                )
                session.add(obj)
                session.commit()
                print(obj.id, "created", title)
            else:
                created = api.add_collection(
                    api_root_id=root_uuid,
                    title=title,
                    description=description or None,
                    alias=alias or None,
                    is_public=flag(public),
                    is_public_write=flag(public_write),
                )
                print(created.id, "created", title)

        else:
            sys.exit(f"unknown helper command {command}")


if __name__ == "__main__":
    main(*sys.argv[1:])
PY
}

taxii_py() {
    "$PYTHON" -I "$TMP/taxii.py" "$@"
}

# server_py COMMAND ARGS...: server-side helper; output in $TMP/server.out.
server_py() {
    local rc=0
    if [[ ! -x $VENV/bin/python ]]; then
        err "OpenTAXII is not installed: $VENV/bin/python missing"
        hint "run: $0 install"
        return 1
    fi
    if (( EUID != 0 )); then
        err "server-side checks need root"
        return 1
    fi
    detail "server helper: $*"
    runuser -u "$SERVICE_USER" -- env -C / OPENTAXII_CONFIG="$SERVER_YML" \
        OTCTL_PASSWORD="$LOCAL_PASSWORD" "$VENV/bin/python" -I - "$@" \
        <"$TMP/server.py" >"$TMP/server.out" 2>"$TMP/server.err" || rc=$?
    detail_file "$TMP/server.out"
    detail_file "$TMP/server.err"
    if (( rc != 0 )); then
        err "server-side helper '$1' failed (exit $rc); end of its output:"
        tail -n 15 "$TMP/server.err" | redact_stream | sed -e '/^$/d' -e 's/^/    /' >&2
        return 1
    fi
}

# ---------------------------------------------------------------------------
# HTTP and TAXII
# ---------------------------------------------------------------------------

curl_quote() {
    local s=${1//\\/\\\\}
    printf '"%s"' "${s//\"/\\\"}"
}

# One curl config per side keeps credentials out of the process list and logs.
write_curl_configs() {
    {
        if [[ $LOCAL_URL == https://* ]]; then
            printf 'cacert = %s\n' "$(curl_quote "$TLS_CERT")"
        fi
    } >"$TMP/local-anon.curlrc"
    {
        cat "$TMP/local-anon.curlrc"
        printf 'user = %s\n' "$(curl_quote "$LOCAL_USER:$LOCAL_PASSWORD")"
    } >"$TMP/local.curlrc"
    {
        case $REMOTE_AUTH in
            bearer) printf 'header = %s\n' "$(curl_quote "Authorization: Bearer $REMOTE_TOKEN")" ;;
            basic) printf 'user = %s\n' "$(curl_quote "$REMOTE_USER:$REMOTE_PASSWORD")" ;;
        esac
        if [[ -n $REMOTE_CA ]]; then
            printf 'cacert = %s\n' "$(curl_quote "$REMOTE_CA")"
        fi
        if is_yes "$REMOTE_INSECURE"; then
            printf 'insecure\n'
        fi
    } >"$TMP/remote.curlrc"
}

# http SIDE METHOD URL [BODY_FILE]
# SIDE: local, local-anon (no credentials) or remote. GET parameters come
# from the QUERY array (reset after the call). Response body in $TMP/body.
# Sets HTTP_CODE (000 when no complete response), HTTP_TIME, HTTP_UP,
# HTTP_DOWN and HTTP_ERR. Always returns 0: callers look at HTTP_CODE.
http() {
    local side=$1 method=$2 url=$3 body=${4:-} rc=0 q
    local -a args=(--silent --show-error --config "$TMP/$side.curlrc"
        --output "$TMP/body" --write-out '%{http_code} %{time_total} %{size_upload} %{size_download}'
        --connect-timeout 20 --max-time "$HTTP_TIMEOUT" --header "Accept: $TAXII_MT")
    if [[ $method == GET ]]; then
        args+=(--get)
        for q in "${QUERY[@]}"; do
            args+=(--data-urlencode "$q")
        done
    else
        args+=(--request "$method")
    fi
    if [[ -n $body ]]; then
        args+=(--header "Content-Type: $TAXII_MT" --data-binary "@$body")
    fi
    args+=(--dump-header "$TMP/headers")
    : >"$TMP/body"
    : >"$TMP/headers"
    curl "${args[@]}" "$url" >"$TMP/http.meta" 2>"$TMP/http.err" || rc=$?
    HTTP_CODE="" HTTP_TIME="" HTTP_UP="" HTTP_DOWN=""
    read -r HTTP_CODE HTTP_TIME HTTP_UP HTTP_DOWN <"$TMP/http.meta" || true
    HTTP_ERR=$(head -n 1 "$TMP/http.err")
    if (( rc != 0 )); then
        HTTP_CODE=000
        HTTP_ERR="${HTTP_ERR:-curl exit code $rc} (curl exit $rc)"
    fi
    HTTP_CODE=${HTTP_CODE:-000}
    HTTP_CTYPE=$(sed -n 's/^[Cc]ontent-[Tt]ype:[[:space:]]*//p' "$TMP/headers" | tail -n 1 | tr -d '\r')
    detail "curl: $method $url${QUERY[*]:+ [${QUERY[*]}]} -> HTTP $HTTP_CODE in ${HTTP_TIME:-?}s (sent $(human_size "${HTTP_UP:-0}"), received $(human_size "${HTTP_DOWN:-0}"))${HTTP_ERR:+, curl: $HTTP_ERR}"
    if (( DEBUG )); then
        detail "response headers:"
        detail_file "$TMP/headers"
        head -c 2000 "$TMP/body" >"$TMP/body.head"
        detail "response body (first 2000 bytes):"
        detail_file "$TMP/body.head"
    fi
    QUERY=()
    return 0
}

side_label() {
    case $1 in
        local*) echo "local OpenTAXII ($LOCAL_URL)" ;;
        remote) echo "remote TAXII server (${REMOTE_URL%%/taxii*})" ;;
    esac
}

# http_hint SIDE: a likely cause for the last HTTP failure, or nothing.
http_hint() {
    local side=${1%-anon}
    case $HTTP_CODE in
        000)
            case $HTTP_ERR in
                *"resolve host"*)
                    echo "the host name does not resolve from this machine: check the URL and DNS (/etc/resolv.conf)" ;;
                *"onnection refused"* | *"onnect to server"* | *"ailed to connect"*)
                    if [[ $side == local ]]; then
                        echo "nothing listens on $LOCAL_URL: see '$0 status' and '$0 logs'"
                    else
                        echo "the remote port is closed or filtered"
                    fi ;;
                *"wrong version number"* | *"packet length too long"* | *"record layer failure"*)
                    echo "the server answers plain HTTP to an HTTPS request: use http://, or for the local server check TLS in $CONFIG and run '$0 install'" ;;
                *"mpty reply"* | *"reset by peer"*)
                    echo "the server expects HTTPS: use https://, or for the local server check TLS in $CONFIG and run '$0 install'" ;;
                *"certificate"* | *"SSL"* | *"subject name"* | *"issuer"*)
                    if [[ $side == local ]]; then
                        echo "TLS check failed: $TLS_CERT must be the server certificate and cover the host in $LOCAL_URL"
                    else
                        echo "TLS check failed: set REMOTE_CA to the CA certificate of the remote server (REMOTE_INSECURE=yes skips the check, for tests only)"
                    fi ;;
                *"imed out"* | *"imeout"*)
                    echo "no answer in time: the server needs too long for this page (ask for smaller pages with --limit, or raise HTTP_TIMEOUT), or a firewall or proxy in between" ;;
                *"roxy"*)
                    echo "proxy problem: check the https_proxy and no_proxy environment variables" ;;
            esac ;;
        400) echo "the server rejected the request: one invalid STIX object rejects the whole page on OpenTAXII" ;;
        401)
            if [[ $side == local ]]; then
                echo "wrong LOCAL_USER or LOCAL_PASSWORD: '$0 check local' compares the password with the server database, '$0 setup' stores the config password"
            elif [[ $REMOTE_AUTH == bearer ]]; then
                echo "the remote server refused REMOTE_TOKEN (OpenCTI: profile > API access shows the token)"
            elif [[ $REMOTE_AUTH == basic ]]; then
                echo "the remote server refused REMOTE_USER/REMOTE_PASSWORD (OpenCTI only accepts basic auth when enabled, and prefers REMOTE_AUTH=bearer)"
            else
                echo "the remote server wants credentials: set REMOTE_AUTH"
            fi ;;
        403) echo "authenticated, but this account may not use this collection or API root" ;;
        404) echo "not found: check the API root URL and the collection ID for the $side side" ;;
        406) echo "the server refused 'Accept: $TAXII_MT': not a TAXII 2.1 endpoint, or a proxy changes the headers" ;;
        413) echo "request too big: lower PUSH_BATCH or PAGE_LIMIT (--limit), or raise MAX_CONTENT_LENGTH and the proxy body size limit" ;;
        415) echo "the server refused 'Content-Type: $TAXII_MT'" ;;
        422) echo "the server could not process the objects: see the message above" ;;
        502 | 503 | 504)
            if [[ $side == local ]]; then
                echo "a proxy in front of the local server gave up waiting (HTTP $HTTP_CODE): '$0 logs' shows whether gunicorn hit TIMEOUT; smaller pages (--limit, --batch for push) help"
            else
                echo "a proxy in front of the remote TAXII server gave up waiting for it (HTTP $HTTP_CODE): ask for smaller pages with --limit (--batch for push), or retry later"
            fi ;;
        5??)
            if [[ $side == local ]]; then
                echo "server error: '$0 logs' shows the Python traceback"
            else
                echo "remote server error: retry later, or ask for smaller pages with --limit"
            fi ;;
    esac
}

# http_problem SIDE WHAT: one line describing the last failed request.
http_problem() {
    if [[ $HTTP_CODE == 000 ]]; then
        printf '%s: no answer from the %s: %s' "$2" "$(side_label "$1")" "$HTTP_ERR"
    else
        printf '%s: %s answered HTTP %s: %s' "$2" "$(side_label "$1")" "$HTTP_CODE" "$(taxii_py error "$TMP/body")"
    fi
}

# http_fail SIDE WHAT: print the last failed request and a hint.
http_fail() {
    err "$(http_problem "$1" "$2")"
    local h
    h=$(http_hint "$1")
    if [[ -n $h ]]; then hint "$h"; fi
}

# ---------------------------------------------------------------------------
# TAXII client (misp-cabby), with curl to explain its failures
# ---------------------------------------------------------------------------

write_client_config() {
    local local_ca=""
    if [[ $LOCAL_URL == https://* ]]; then local_ca=$TLS_CERT; fi
    local insecure=no
    if is_yes "$REMOTE_INSECURE"; then insecure=yes; fi
    OTC_TIMEOUT=$HTTP_TIMEOUT OTC_ERROR_FILE="$TMP/client-error.json" \
        OTC_LOCAL_URL=$LOCAL_URL OTC_LOCAL_USER=$LOCAL_USER OTC_LOCAL_PASSWORD=$LOCAL_PASSWORD \
        OTC_LOCAL_CA=$local_ca OTC_REMOTE_URL=$REMOTE_URL OTC_REMOTE_AUTH=$REMOTE_AUTH \
        OTC_REMOTE_TOKEN=$REMOTE_TOKEN OTC_REMOTE_USER=$REMOTE_USER \
        OTC_REMOTE_PASSWORD=$REMOTE_PASSWORD OTC_REMOTE_CA=$REMOTE_CA OTC_REMOTE_INSECURE=$insecure \
        "$PYTHON" -I "$TMP/taxii.py" client-config "$TMP/client.json"
}

client_py() {
    "$ENV_DIR/bin/python" -I "$TMP/client.py" "$TMP/client.json" "$@"
}

# need_client: the TAXII client is installed, or stop with what to do.
need_client() {
    if [[ -n $CLIENT_OK ]]; then return 0; fi
    if [[ -x $ENV_DIR/bin/python ]] && "$ENV_DIR/bin/python" -c 'import cabby.client21' >/dev/null 2>&1; then
        CLIENT_OK=$("$ENV_DIR/bin/python" -c 'from importlib.metadata import version; print(version("misp-cabby"))' 2>/dev/null || echo "?")
        detail "TAXII client: misp-cabby $CLIENT_OK in $ENV_DIR"
        return 0
    fi
    die "the TAXII client (misp-cabby) is not installed in $ENV_DIR" \
        "set it up with: $SETUP_ENV" \
        "or use curl: add --curl to the command, or set TAXII_CLIENT=curl in $CONFIG"
}

# use_client SIDE: 0 when the TAXII client handles requests to SIDE.
use_client() {
    local side=${1%-anon} url
    if [[ $CLIENT_MODE != cabby ]]; then return 1; fi
    if [[ $side == local ]]; then url=$LOCAL_URL; else url=$REMOTE_URL; fi
    if [[ $url != https://* ]]; then
        if [[ -z ${CLIENT_HTTP_WARNED[$side]:-} ]]; then
            warn "misp-cabby only speaks HTTPS: curl handles the $side side ($url)"
            CLIENT_HTTP_WARNED[$side]=1
        fi
        return 1
    fi
    need_client
}

transport() {
    if use_client "$1" 2>/dev/null; then
        echo "TAXII client misp-cabby $CLIENT_OK"
    else
        echo "curl"
    fi
}

# resource_url SIDE KIND [COLLECTION_ID]
resource_url() {
    local root=${ROOT_URL[${1%-anon}]:-}
    case $2 in
        discovery) echo "$LOCAL_URL/taxii2/" ;;
        apiroot) echo "$root" ;;
        collections) echo "${root}collections/" ;;
        collection) echo "${root}collections/$3/" ;;
        objects1) echo "${root}collections/$3/objects/" ;;
    esac
}

# fetch SIDE KIND [COLLECTION_ID]: one TAXII resource into $TMP/body.
# KIND: discovery, apiroot, collections, collection, objects1 (first object).
# Returns 1 on failure; fetch_fail then explains it.
fetch() {
    local side=$1 kind=$2 id=${3:-} rc=0
    if use_client "$side"; then
        FETCH_VIA=client
        rm -f "$TMP/client-error.json"
        client_py get "$side" "$kind" "${ROOT_URL[${side%-anon}]:-}" "$id" >"$TMP/body" 2>"$TMP/client.err" || rc=$?
        detail_file "$TMP/client.err"
        return "$rc"
    fi
    FETCH_VIA=curl
    if [[ $kind == objects1 ]]; then QUERY=(limit=1); fi
    http "$side" GET "$(resource_url "$side" "$kind" "$id")"
    [[ $HTTP_CODE == 200 ]]
}

# fetch_fail SIDE WHAT [fail]: explain the last failed fetch. With "fail",
# the first line counts as a failed check.
fetch_fail() {
    if [[ $FETCH_VIA == client ]]; then
        client_failure "$@"
    elif [[ ${3:-} == fail ]]; then
        fail "$(http_problem "$1" "$2")" "$(http_hint "$1")"
    else
        http_fail "$1" "$2"
    fi
}

# client_hint MESSAGE: a likely cause for a TAXII client error, or nothing.
client_hint() {
    case $1 in
        *"Expected a TAXII 2.1 JSON response"*)
            echo "the answer is not 'application/taxii+json;version=2.1' (the server sent Content-Type: ${HTTP_CTYPE:-none}): not a TAXII 2.1 endpoint, or a login page or proxy in between" ;;
        *"Expected HTTP 202"* | *"Expected HTTP 200"*)
            echo "the server answered with another success code than TAXII 2.1 requires; --curl accepts any 2xx" ;;
        *"absolute HTTPS endpoint"*)
            echo "misp-cabby only accepts https:// URLs without user, query or fragment" ;;
        *"another origin"*)
            echo "the API root is on another host or port than the discovery URL" ;;
        *"no continuation"* | *"did not advance"* | *"pagination metadata"*)
            echo "the server breaks the TAXII 2.1 paging rules; --curl stops at that page instead of failing" ;;
        *"added_after"* | *"isoformat"*)
            echo "--added-after needs a timestamp such as 2026-01-31T00:00:00Z" ;;
    esac
}

# client_failure SIDE WHAT [fail]: what the TAXII client reported, then the
# same request through curl for the transport details, then hints.
client_failure() {
    local side=$1 what=$2 level=${3:-err} url h1 h2
    local -a e=()
    if [[ ! -s $TMP/client-error.json ]] || ! taxii_py client-error "$TMP/client-error.json" >"$TMP/client-error.txt"; then
        if [[ $level == fail ]]; then fail "$what: the TAXII client stopped unexpectedly"; else err "$what: the TAXII client stopped unexpectedly"; fi
        tail -n 15 "$TMP/client.err" 2>/dev/null | redact_stream | sed -e '/^$/d' -e 's/^/    /' >&2
        return 0
    fi
    mapfile -t e <"$TMP/client-error.txt"
    # e: side op method url exception message status content_type server_message collection_url
    side=${e[0]}
    what=${what:-${e[1]}}
    if [[ $level == fail ]]; then
        fail "$what: TAXII client: ${e[4]}: ${e[5]}"
    else
        err "$what: TAXII client: ${e[4]}: ${e[5]}"
    fi
    if [[ ${e[6]} != - ]]; then
        info "  the server answered HTTP ${e[6]} (Content-Type: ${e[7]}): ${e[8]}"
    fi
    url=${e[3]}
    if [[ ${e[6]} != - ]]; then
        # The server answered: its status says what went wrong, and curl
        # would only wait for the same answer again. The hints read it.
        HTTP_CODE=${e[6]} HTTP_ERR=""
        HTTP_CTYPE=${e[7]#-}
        url=-
    elif [[ ${e[4]} == ReadTimeout ]]; then
        # No answer in time: curl would wait just as long for nothing.
        HTTP_CODE=000 HTTP_CTYPE=""
        HTTP_ERR="read timed out after ${HTTP_TIMEOUT}s"
        info "  no answer within ${HTTP_TIMEOUT}s (HTTP_TIMEOUT): not repeating the request with curl"
        url=-
    elif [[ ${e[2]} != GET ]]; then
        # Do not send objects twice: a GET of the collection shows the same
        # connection, TLS, credential and permission problems.
        url=${e[9]}
        info "  curl: checking with a GET of the collection instead of repeating the ${e[2]}"
    fi
    if [[ $url != - ]]; then
        http "$side" GET "$url"
        if [[ $HTTP_CODE == 000 ]]; then
            info "  curl: no answer: $HTTP_ERR"
        else
            info "  curl: HTTP $HTTP_CODE in $(secs "$HTTP_TIME"), Content-Type: ${HTTP_CTYPE:-none}: $(taxii_py error "$TMP/body")"
        fi
    fi
    h1=$(client_hint "${e[5]}")
    h2=$(http_hint "$side")
    if [[ -n $h1 ]]; then hint "$h1"; fi
    if [[ -n $h2 && $h2 != "$h1" ]]; then hint "$h2"; fi
}

# client_transfer RESUME_PREFIX CLIENT_ARGS...: run "client.py transfer",
# turn its events into log lines, stop with the curl diagnosis on failure.
client_transfer() {
    local prefix=$1 event a b c d e f g ended=0 failed=0
    shift
    rm -f "$TMP/client-error.json"
    exec {DATA_FD}>&1
    while IFS=$'\x1f' read -r event a b c d e f g; do
        case $event in
            INFO) info "$a" ;;
            OK) ok "$a" ;;
            WARN) warn "$a" ;;
            DETAIL) detail "$a" ;;
            RESUME) RESUME_HINT="${a:+$prefix $a}" ;;
            CONTINUE) info "continue with: $prefix $a" ;;
            TOTALS)
                TOTAL_PAGES=$a TOTAL_PULLED=$b TOTAL_OK=$c TOTAL_FAILED=$d TOTAL_PENDING=$e
                TOTAL_SKIPPED=$f TOTAL_PRESENT=$g ;;
            WATERMARK)
                PULL_COMPLETE=1 WM_STAMPS=() WM_DATE=$b
                if [[ $a != - ]]; then WM_STAMPS=("$a"); fi ;;
            REJECTS) REJECTS=$a ;;
            ERROR) failed=1 ;;
            END) ended=1 ;;
            *) detail "client: $event $a" ;;
        esac
    done < <(client_py transfer "$@" 2>"$TMP/client.err" || true)
    exec {DATA_FD}>&-
    detail_file "$TMP/client.err"
    if (( failed )); then
        client_failure "" ""
        exit 1
    fi
    if (( ! ended )); then
        err "the TAXII client stopped unexpectedly; end of its output:"
        tail -n 20 "$TMP/client.err" | redact_stream | sed -e '/^$/d' -e 's/^/    /' >&2
        exit 1
    fi
}

# resolve_root SIDE: sets ROOT_URL[SIDE]. Returns 1 after printing why not.
resolve_root() {
    local side=$1 default
    if [[ -n ${ROOT_URL[$side]:-} ]]; then return 0; fi
    if [[ $side == remote ]]; then
        ROOT_URL[remote]=$REMOTE_URL
        return 0
    fi
    if [[ -n $LOCAL_ROOT_ID ]]; then
        ROOT_URL[local]="$LOCAL_URL/taxii2/$LOCAL_ROOT_ID/"
        return 0
    fi
    if ! fetch local-anon discovery; then
        fetch_fail local-anon "discovery"
        return 1
    fi
    if ! default=$(taxii_py discovery "$TMP/body" | head -n 1); then
        err "cannot read the discovery answer"
        return 1
    fi
    if [[ $default == - ]]; then
        err "the local server has no default API root"
        hint "set LOCAL_ROOT_ID in $CONFIG, or run: $0 setup"
        return 1
    fi
    ROOT_URL[local]="$LOCAL_URL$default"
    detail "local API root (discovery default): ${ROOT_URL[local]}"
}

# resolve_collection SIDE: sets COLLECTION_ID[SIDE] and COLLECTION_URL[SIDE].
resolve_collection() {
    local side=$1 id title var ids=()
    if [[ -n ${COLLECTION_URL[$side]:-} ]]; then return 0; fi
    resolve_root "$side" || return 1
    if [[ $side == local ]]; then
        id=$LOCAL_COLLECTION_ID title=$LOCAL_COLLECTION_TITLE var=LOCAL
    else
        id=$REMOTE_COLLECTION_ID title=$REMOTE_COLLECTION_TITLE var=REMOTE
    fi
    if [[ -z $id ]]; then
        if [[ -z $title ]]; then
            err "no $side collection configured"
            hint "set ${var}_COLLECTION_ID (or ${var}_COLLECTION_TITLE) in $CONFIG"
            return 1
        fi
        if ! fetch "$side" collections; then
            fetch_fail "$side" "list $side collections"
            return 1
        fi
        taxii_py find-collection "$TMP/body" "$title" >"$TMP/ids" || return 1
        mapfile -t ids <"$TMP/ids"
        case ${#ids[@]} in
            0)
                err "no $side collection titled '$title'"
                hint "'$0 collections $side' lists them; set ${var}_COLLECTION_ID or ${var}_COLLECTION_TITLE"
                return 1 ;;
            1) id=${ids[0]} ;;
            *)
                err "${#ids[@]} $side collections are titled '$title'"
                hint "set ${var}_COLLECTION_ID to the one to use"
                return 1 ;;
        esac
        info "$side collection '$title' has ID $id (set ${var}_COLLECTION_ID=$id to skip this lookup)"
    fi
    COLLECTION_ID[$side]=$id
    COLLECTION_URL[$side]="${ROOT_URL[$side]}collections/$id/"
}

# collection_access SIDE read|write: the account may read or write.
collection_access() {
    local side=$1 mode=$2 id can_read can_write title
    if ! fetch "$side" collection "${COLLECTION_ID[$side]}"; then
        fetch_fail "$side" "$side collection ${COLLECTION_ID[$side]}"
        return 1
    fi
    taxii_py collection "$TMP/body" >"$TMP/collection" || return 1
    read -r id can_read can_write title <"$TMP/collection" || true
    info "$side collection '$title' ($id): read $can_read, write $can_write"
    if [[ $mode == read && $can_read != yes ]]; then
        err "the $side account may not read collection $id"
        return 1
    fi
    if [[ $mode == write && $can_write != yes ]]; then
        err "the $side account may not write to collection $id"
        if [[ $side == local ]]; then hint "LOCAL_USER must be an admin: run '$0 setup'"; fi
        return 1
    fi
}

# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

check_local() {
    local problem state since listeners default roots accounts password
    step "check local"
    problem=$(side_config_problem local)
    if [[ -n $problem ]]; then fail "config: $problem"; fi

    if [[ ! -f $UNIT_FILE ]]; then
        fail "service $SERVICE_NAME is not installed ($UNIT_FILE missing)" "run: $0 install"
        return 0
    fi
    state=$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)
    if [[ $state == active ]]; then
        since=$(systemctl show -p ActiveEnterTimestamp --value "$SERVICE_NAME" 2>/dev/null || true)
        pass "service $SERVICE_NAME: active since $since"
    else
        fail "service $SERVICE_NAME: ${state:-unknown}" "start it with '$0 start'; why it stopped: '$0 logs'"
        return 0
    fi

    listeners=$(ss -Hltn "sport = :$LISTEN_PORT" 2>/dev/null || true)
    if [[ -n $listeners ]]; then
        pass "listening on port $LISTEN_PORT: $(awk '{print $4}' <<<"$listeners" | paste -sd' ' -)"
    else
        fail "nothing listens on port $LISTEN_PORT" "'$0 logs' shows why gunicorn did not bind"
    fi

    http local-anon GET "$LOCAL_URL/management/health"
    if [[ $HTTP_CODE == 200 ]]; then
        pass "health $LOCAL_URL/management/health: HTTP 200 in $(secs "$HTTP_TIME")"
    else
        fail "$(http_problem local-anon health)" "$(http_hint local-anon)"
        return 0
    fi

    info "TAXII requests through: $(transport local)"
    if fetch local-anon discovery && taxii_py discovery "$TMP/body" >"$TMP/discovery"; then
        default=$(head -n 1 "$TMP/discovery")
        roots=$(tail -n +2 "$TMP/discovery" | paste -sd' ' -)
        pass "discovery: API roots ${roots:-none}, default ${default/#-/none}"
        if [[ -n $LOCAL_ROOT_ID && " $roots " != *"/taxii2/$LOCAL_ROOT_ID/"* ]]; then
            fail "LOCAL_ROOT_ID $LOCAL_ROOT_ID is not an API root of the server" "run '$0 setup' to create it"
        fi
        if [[ -z $LOCAL_ROOT_ID && $default == - ]]; then
            fail "no default API root and no LOCAL_ROOT_ID" "run '$0 setup'"
        fi
    elif ! is_yes "$PUBLIC_DISCOVERY"; then
        info "discovery needs credentials (PUBLIC_DISCOVERY=no)"
    else
        fetch_fail local-anon discovery fail
    fi

    if (( EUID == 0 )) && server_py auth-check "$LOCAL_USER"; then
        accounts=$(sed -n 's/^accounts //p' "$TMP/server.out")
        password=$(sed -n 's/^password //p' "$TMP/server.out")
        case $password in
            ok) pass "account $LOCAL_USER exists, LOCAL_PASSWORD matches the server database" ;;
            wrong) fail "account $LOCAL_USER exists, but LOCAL_PASSWORD does not match the server database ($(describe_secret "$LOCAL_PASSWORD"))" \
                "'$0 setup' stores LOCAL_PASSWORD on the server" ;;
            *) fail "no account $LOCAL_USER on the server (accounts: $accounts)" "'$0 setup' creates it" ;;
        esac
    elif (( EUID != 0 )); then
        info "account check against the server database skipped (needs root)"
    else
        fail "cannot check the account in the server database" "see the error above"
    fi
    if [[ -e /tmp/auth.db || -e /tmp/data.db ]]; then
        warn "found /tmp/auth.db or /tmp/data.db: OpenTAXII's built-in defaults, written when an opentaxii-* command ran without OPENTAXII_CONFIG. The service does not use them."
    fi

    if ! resolve_root local; then
        fail "cannot find the local API root"
        return 0
    fi
    if fetch local collections && taxii_py collections "$TMP/body" >"$TMP/collections"; then
        pass "authenticated as $LOCAL_USER: $(wc -l <"$TMP/collections" | tr -d ' ') collections in ${ROOT_URL[local]}"
    else
        fetch_fail local "authenticated request as $LOCAL_USER" fail
        return 0
    fi

    if [[ -z $LOCAL_COLLECTION_ID && -z $LOCAL_COLLECTION_TITLE ]]; then
        info "no LOCAL_COLLECTION_ID or LOCAL_COLLECTION_TITLE configured: collection checks skipped"
        return 0
    fi
    if ! resolve_collection local; then
        fail "local collection not found" "'$0 setup' creates the configured collection"
        return 0
    fi
    check_collection local
}

check_remote() {
    local problem host addresses var max title
    step "check remote"
    problem=$(side_config_problem remote)
    if [[ -n $problem ]]; then
        fail "config: $problem"
        return 0
    fi
    host=${REMOTE_URL#*://}
    host=${host%%/*}
    host=${host%:*}
    host=${host#[}
    host=${host%]}
    if [[ $host =~ ^[0-9.]+$ || $host == *:* ]]; then
        info "DNS: $host is an IP address"
    elif addresses=$(getent ahosts "$host" 2>/dev/null | awk '{print $1}' | sort -u | paste -sd' ' -); [[ -n $addresses ]]; then
        pass "DNS: $host is $addresses"
    else
        fail "DNS: $host does not resolve from this machine" "check the name in REMOTE_URL and /etc/resolv.conf"
        return 0
    fi
    for var in https_proxy HTTPS_PROXY http_proxy no_proxy; do
        if [[ -n ${!var:-} ]]; then info "$var is set: $(redact "${!var}")"; fi
    done

    info "TAXII requests through: $(transport remote)"
    resolve_root remote
    if fetch remote apiroot && taxii_py apiroot "$TMP/body" >"$TMP/apiroot"; then
        read -r max title <"$TMP/apiroot" || true
        pass "API root $REMOTE_URL: '$title', max_content_length $max"
    else
        fetch_fail remote "API root $REMOTE_URL" fail
        if [[ $HTTP_CODE == 000 || $HTTP_CODE == 401 || $HTTP_CODE == 403 ]]; then
            return 0
        fi
    fi

    if fetch remote collections && taxii_py collections "$TMP/body" >"$TMP/collections"; then
        pass "collections: $(wc -l <"$TMP/collections" | tr -d ' ') visible to this account"
        detail_file "$TMP/collections"
    else
        fetch_fail remote "list collections" fail
        return 0
    fi

    if ! resolve_collection remote; then
        fail "remote collection not found"
        return 0
    fi
    check_collection remote
}

# check_collection SIDE: collection info and a one-object read.
check_collection() {
    local side=$1 id can_read can_write title count more types next
    if fetch "$side" collection "${COLLECTION_ID[$side]}" && taxii_py collection "$TMP/body" >"$TMP/collection"; then
        read -r id can_read can_write title <"$TMP/collection" || true
        if [[ $can_read == yes ]]; then
            pass "$side collection '$title' ($id): read $can_read, write $can_write"
        else
            fail "$side collection '$title' ($id): this account may not read it"
        fi
        if [[ $side == local && $can_write != yes ]]; then
            fail "$side collection: this account may not write to it" "LOCAL_USER must be an admin: run '$0 setup'"
        fi
    else
        fetch_fail "$side" "$side collection ${COLLECTION_ID[$side]}" fail
        return 0
    fi
    if fetch "$side" objects1 "${COLLECTION_ID[$side]}" && taxii_py page "$TMP/body" "$TMP/envelope.json" >"$TMP/page"; then
        read -r count more types next <"$TMP/page" || true
        if [[ $count == 0 ]]; then
            pass "$side objects: readable, collection empty"
        else
            pass "$side objects: readable (first object: $types, more: $more)"
        fi
    else
        fetch_fail "$side" "$side objects" fail
    fi
}

cmd_check() {
    local what=${1:-all}
    case $what in
        local) check_local ;;
        remote) check_remote ;;
        all)
            check_local
            if [[ -n $REMOTE_URL ]]; then
                check_remote
            else
                info "REMOTE_URL not set: remote checks skipped"
            fi ;;
        *) usage_error "check takes local, remote or all" ;;
    esac
    step "summary"
    if (( CHECK_FAILED )); then
        die "$CHECK_FAILED check(s) failed"
    fi
    ok "all checks passed"
}

# ---------------------------------------------------------------------------
# Installation
# ---------------------------------------------------------------------------

preflight() {
    local listeners avail rc
    step "preflight"
    if [[ ! -d /run/systemd/system ]]; then
        die "systemd is not running here (PID 1 is $(ps -p 1 -o comm= 2>/dev/null || echo unknown))" \
            "this script needs a machine or container managed by systemd"
    fi
    if [[ -r /etc/os-release ]]; then
        # shellcheck source=/dev/null
        local os_id os_like os_name
        os_id=$(. /etc/os-release && echo "${ID:-}")
        os_like=$(. /etc/os-release && echo "${ID_LIKE:-}")
        os_name=$(. /etc/os-release && echo "${PRETTY_NAME:-}")
        if [[ $os_id == debian || $os_id == ubuntu || $os_like == *debian* ]]; then
            ok "system: $os_name"
        else
            warn "system: $os_name: only Debian and Ubuntu are tested (apt-get is used)"
        fi
    fi
    if ! command -v apt-get >/dev/null; then
        die "apt-get not found" "install python3-venv, curl, openssl and ca-certificates by hand, then rerun"
    fi
    if [[ $CLIENT_MODE == cabby ]]; then
        need_client
        ok "TAXII client: misp-cabby $CLIENT_OK in $ENV_DIR"
    fi

    listeners=$(ss -Hltnp "sport = :$LISTEN_PORT" 2>/dev/null || true)
    if [[ -n $listeners ]]; then
        if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
            ok "port $LISTEN_PORT is used by $SERVICE_NAME (will be restarted)"
        else
            die "port $LISTEN_PORT is already used: $(awk '{print $4, $6}' <<<"$listeners" | paste -sd' ' -)" \
                "set LISTEN_PORT to a free port in $CONFIG"
        fi
    else
        ok "port $LISTEN_PORT is free"
    fi

    mkdir -p "${INSTALL_DIR%/*}"
    avail=$(df -Pm "${INSTALL_DIR%/*}" | awk 'NR == 2 {print $4}')
    if (( ${avail:-0} < 300 )); then
        warn "only ${avail} MB free under ${INSTALL_DIR%/*}: the virtualenv needs about 150 MB"
    else
        ok "disk: ${avail} MB free under ${INSTALL_DIR%/*}"
    fi

    if [[ $OPENTAXII_PACKAGE == *://* ]]; then
        rc=0
        curl -sSfL --range 0-0 -o /dev/null --max-time 30 "$OPENTAXII_PACKAGE" 2>"$TMP/curl.err" || rc=$?
        if (( rc == 0 )); then
            ok "package reachable: $OPENTAXII_PACKAGE"
        else
            die "cannot download $OPENTAXII_PACKAGE: $(tr -s '\n' ' ' <"$TMP/curl.err")" \
                "no internet access? Set https_proxy, or put the .whl next to the script and set OPENTAXII_PACKAGE to its file name"
        fi
    elif [[ ! -f $OPENTAXII_PACKAGE ]]; then
        die "OPENTAXII_PACKAGE file not found: $OPENTAXII_PACKAGE"
    else
        ok "package file: $OPENTAXII_PACKAGE"
    fi
    rc=0
    curl -sSf -o /dev/null --max-time 30 https://pypi.org/simple/pip/ 2>"$TMP/curl.err" || rc=$?
    if (( rc == 0 )); then
        ok "PyPI reachable (dependencies)"
    elif [[ -x $VENV/bin/python ]]; then
        warn "PyPI not reachable: $(tr -s '\n' ' ' <"$TMP/curl.err") - fine if nothing new must be installed"
    else
        die "PyPI not reachable: $(tr -s '\n' ' ' <"$TMP/curl.err")" \
            "pip downloads the dependencies from pypi.org: set https_proxy or PIP_INDEX_URL"
    fi
}

install_packages() {
    local pkg status missing=()
    step "system packages"
    for pkg in python3 python3-venv curl openssl ca-certificates; do
        status=$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)
        if [[ $status != "install ok installed" ]]; then
            missing+=("$pkg")
        fi
    done
    if (( ${#missing[@]} == 0 )); then
        ok "python3, python3-venv, curl, openssl and ca-certificates already installed"
        return 0
    fi
    export DEBIAN_FRONTEND=noninteractive
    run "apt-get update" apt-get update -q
    run "apt-get install ${missing[*]}" apt-get install -y -q --no-install-recommends "${missing[@]}"
    ok "installed ${missing[*]}"
}

create_user_and_dirs() {
    step "user and directories"
    if id -u "$SERVICE_USER" >/dev/null 2>&1; then
        ok "user $SERVICE_USER exists"
    else
        run "create system user $SERVICE_USER" useradd --system --user-group \
            --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
    fi
    install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$DATA_DIR"
    # Files left by a previous installation may belong to an older uid.
    chown -R "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
    install -d -o root -g "$SERVICE_USER" -m 0750 "$CONF_DIR"
    install -d -m 0755 "$INSTALL_DIR"
    ok "$INSTALL_DIR, $CONF_DIR and $DATA_DIR ready"
}

install_venv() {
    local force=$1 system_python venv_python versions extra=()
    local -a packages=("$OPENTAXII_PACKAGE" "$GUNICORN_PACKAGE")
    step "python environment"
    system_python=$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
    if [[ -x $VENV/bin/python ]]; then
        venv_python=$("$VENV/bin/python" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || echo broken)
        if [[ ${venv_python%.*} != "${system_python%.*}" ]]; then
            warn "$VENV uses Python $venv_python, the system has $system_python: recreating it"
            safe_rm "$VENV"
        fi
    fi
    if [[ ! -x $VENV/bin/python ]]; then
        run "create virtualenv $VENV (Python $system_python)" python3 -m venv "$VENV"
    else
        ok "virtualenv $VENV exists (Python $venv_python)"
    fi
    run "upgrade pip" "$VENV/bin/pip" install --disable-pip-version-check -q -U pip
    case "$AUTH_DB_URL $DATA_DB_URL" in
        *mysql+pymysql*) packages+=(PyMySQL) ;;
    esac
    case "$AUTH_DB_URL $DATA_DB_URL" in
        *postgresql*) packages+=(psycopg2-binary) ;;
    esac
    if [[ -n $EXTRA_PIP_PACKAGES ]]; then
        read -r -a extra <<<"$EXTRA_PIP_PACKAGES"
        packages+=("${extra[@]}")
    fi
    run "pip install ${packages[*]##*/}" "$VENV/bin/pip" install --disable-pip-version-check -q "${packages[@]}"
    if [[ $force == yes ]]; then
        run "reinstall ${OPENTAXII_PACKAGE##*/} (--force)" "$VENV/bin/pip" install \
            --disable-pip-version-check -q --force-reinstall --no-deps "$OPENTAXII_PACKAGE"
    fi
    versions=$("$VENV/bin/python" -c 'from importlib.metadata import version as v; print(v("misp-opentaxii"), v("gunicorn"))')
    ok "installed misp-opentaxii ${versions% *}, gunicorn ${versions#* }"
    if [[ ${versions% *} != "$OPENTAXII_VERSION" ]]; then
        warn "OPENTAXII_VERSION is $OPENTAXII_VERSION but misp-opentaxii ${versions% *} is installed"
    fi
}

install_tls() {
    local san dir
    step "TLS"
    if ! is_yes "$TLS"; then
        info "TLS=no: the server speaks plain HTTP on $LOCAL_URL"
        return 0
    fi
    if [[ -f $TLS_CERT && -f $TLS_KEY ]]; then
        if ! openssl x509 -noout -in "$TLS_CERT" 2>/dev/null; then
            die "$TLS_CERT is not a PEM certificate"
        fi
        if [[ $(openssl x509 -noout -pubkey -in "$TLS_CERT" | sha256sum) != "$(openssl pkey -pubout -in "$TLS_KEY" 2>/dev/null | sha256sum)" ]]; then
            die "$TLS_KEY does not match $TLS_CERT" "delete both to get a new self-signed certificate"
        fi
        if ! openssl x509 -noout -checkend 0 -in "$TLS_CERT" >/dev/null; then
            die "$TLS_CERT has expired" "delete $TLS_CERT and $TLS_KEY to get a new self-signed certificate"
        fi
        if ! openssl x509 -noout -checkend 2592000 -in "$TLS_CERT" >/dev/null; then
            warn "$TLS_CERT expires within 30 days"
        fi
        ok "using $TLS_CERT ($(openssl x509 -noout -subject -enddate -in "$TLS_CERT" | paste -sd' ' -))"
    elif [[ -e $TLS_CERT || -e $TLS_KEY ]]; then
        die "only one of $TLS_CERT and $TLS_KEY exists" "provide both, or delete the one left to get a new self-signed pair"
    else
        dir=${TLS_CERT%/*}
        install -d -o root -g "$SERVICE_USER" -m 0750 "$dir" "${TLS_KEY%/*}"
        san="DNS:$DOMAIN,DNS:localhost,IP:127.0.0.1"
        if [[ $LISTEN_ADDRESS =~ ^[0-9.]+$ && $LISTEN_ADDRESS != 0.0.0.0 && $LISTEN_ADDRESS != 127.0.0.1 ]]; then
            san+=",IP:$LISTEN_ADDRESS"
        fi
        run "create a self-signed certificate for $san, valid $TLS_DAYS days" \
            openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days "$TLS_DAYS" \
            -subj "/CN=$DOMAIN" -addext "subjectAltName=$san" \
            -keyout "$TLS_KEY" -out "$TLS_CERT"
        chown root:"$SERVICE_USER" "$TLS_CERT" "$TLS_KEY"
        chmod 0644 "$TLS_CERT"
        chmod 0640 "$TLS_KEY"
    fi
    if ! runuser -u "$SERVICE_USER" -- test -r "$TLS_KEY"; then
        die "user $SERVICE_USER cannot read $TLS_KEY" "fix with: chgrp $SERVICE_USER $TLS_KEY && chmod 0640 $TLS_KEY"
    fi
}

yaml_quote() {
    local s=${1//\\/\\\\}
    printf '"%s"' "${s//\"/\\\"}"
}

render_server_yml() {
    local discovery=false
    if is_yes "$PUBLIC_DISCOVERY"; then discovery=true; fi
    cat <<EOF
---
# Generated by opentaxii-ctl.sh from $CONFIG.
# Edit that file and run "opentaxii-ctl.sh install" instead of editing this one.
# OpenTAXII merges this file over its built-in opentaxii/defaults.yml.

domain: $(yaml_quote "$DOMAIN")

support_basic_auth: yes
return_server_error_details: no

auth_api:
  class: opentaxii.auth.sqldb.SQLDatabaseAPI
  parameters:
    db_connection: $(yaml_quote "$AUTH_DB_URL")
    create_tables: yes
    secret: $(yaml_quote "$1")
    token_ttl_secs: $TOKEN_TTL

# TAXII 2.1 only.
taxii1: null

taxii2:
  persistence_api:
    class: opentaxii.persistence.sqldb.Taxii2SQLDatabaseAPI
    parameters:
      db_connection: $(yaml_quote "$DATA_DB_URL")
      create_tables: yes
  title: $(yaml_quote "$SERVER_TITLE")
  public_discovery: $discovery
  max_content_length: $MAX_CONTENT_LENGTH

logging:
  opentaxii: info
  root: info
EOF
}

write_server_config() {
    local secret=$AUTH_SECRET
    step "server configuration"
    if [[ -z $secret ]]; then
        secret=$(server_secret)
        if [[ -n $secret ]]; then
            info "keeping the token signing secret of $SERVER_YML"
        fi
    fi
    if [[ -z $secret || $secret == __AUTH_SECRET__ ]]; then
        secret=$(openssl rand -hex 32)
        info "generated a new token signing secret"
    fi
    SECRETS+=("$secret")
    render_server_yml "$secret" >"$TMP/opentaxii.yml"
    install_file "$TMP/opentaxii.yml" "$SERVER_YML" root "$SERVICE_USER" 0640
}

render_unit() {
    local bind after=network.target tls_args=""
    if [[ $LISTEN_ADDRESS == *:* ]]; then
        bind="[$LISTEN_ADDRESS]:$LISTEN_PORT"
    else
        bind="$LISTEN_ADDRESS:$LISTEN_PORT"
    fi
    if is_yes "$TLS"; then
        tls_args=" \\
    --certfile $TLS_CERT \\
    --keyfile $TLS_KEY"
    fi
    case "$AUTH_DB_URL $DATA_DB_URL" in
        *mysql*) after+=" mariadb.service mysql.service" ;;
        *postgresql*) after+=" postgresql.service" ;;
    esac
    cat <<EOF
# Generated by opentaxii-ctl.sh from $CONFIG.
# Edit that file and run "opentaxii-ctl.sh install" instead of editing this one.
[Unit]
Description=OpenTAXII TAXII 2.1 server
Documentation=https://github.com/MISP/OpenTAXII
After=$after

[Service]
User=$SERVICE_USER
Group=$SERVICE_USER
Environment=OPENTAXII_CONFIG=$SERVER_YML
WorkingDirectory=$DATA_DIR
ExecStart=$VENV/bin/gunicorn opentaxii.http:app \\
    --workers $WORKERS \\
    --timeout $TIMEOUT \\
    --bind $bind \\
    --config python:opentaxii.http \\
    --log-level info \\
    --log-file -$tls_args
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}

write_unit() {
    step "systemd service"
    render_unit >"$TMP/unit"
    install_file "$TMP/unit" "$UNIT_FILE" root root 0644
    run "systemctl daemon-reload" systemctl daemon-reload
    run "enable $SERVICE_NAME at boot" systemctl enable "$SERVICE_NAME"
}

wait_healthy() {
    local i state
    for ((i = 1; i <= 30; i++)); do
        http local-anon GET "$LOCAL_URL/management/health"
        if [[ $HTTP_CODE == 200 ]]; then
            ok "$SERVICE_NAME answers on $LOCAL_URL (after ${i}s)"
            return 0
        fi
        state=$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)
        if [[ $state == failed || $state == inactive ]]; then
            break
        fi
        sleep 1
    done
    err "$SERVICE_NAME is ${state:-unknown} and does not answer on $LOCAL_URL"
    http_fail local-anon "health check"
    show_journal 40
    exit 1
}

restart_service() {
    step "start"
    run "restart $SERVICE_NAME" systemctl restart "$SERVICE_NAME"
    wait_healthy
}

# setup: account, API root and collection from the configuration.
do_setup() {
    local result root_id state default collection_id
    need_side local
    step "account"
    server_py account-ensure "$LOCAL_USER" || exit 1
    result=$(<"$TMP/server.out")
    case $result in
        created) ok "admin account $LOCAL_USER created" ;;
        updated*) ok "account $LOCAL_USER updated: ${result#updated }" ;;
        *) ok "account $LOCAL_USER already matches the config" ;;
    esac

    step "API root"
    server_py root-ensure "$LOCAL_ROOT_ID" "$LOCAL_ROOT_TITLE" "$LOCAL_ROOT_DESCRIPTION" "$LOCAL_ROOT_PUBLIC" || exit 1
    read -r root_id state default <"$TMP/server.out"
    ok "API root $root_id $state (default: $default)"
    if [[ -z $LOCAL_ROOT_ID ]]; then
        info "set LOCAL_ROOT_ID=$root_id in $CONFIG to pin it"
    fi

    step "collection"
    if [[ -z $LOCAL_COLLECTION_ID && -z $LOCAL_COLLECTION_TITLE ]]; then
        info "no LOCAL_COLLECTION_ID or LOCAL_COLLECTION_TITLE: no collection created (later: $0 collection-add TITLE)"
        SETUP_COLLECTION=""
    else
        server_py collection-ensure "$root_id" "$LOCAL_COLLECTION_ID" "$LOCAL_COLLECTION_TITLE" \
            "$LOCAL_COLLECTION_DESCRIPTION" "$LOCAL_COLLECTION_ALIAS" \
            "$LOCAL_COLLECTION_PUBLIC" "$LOCAL_COLLECTION_PUBLIC_WRITE" || exit 1
        read -r collection_id state _ <"$TMP/server.out"
        ok "collection $collection_id $state"
        if [[ -z $LOCAL_COLLECTION_ID ]]; then
            info "set LOCAL_COLLECTION_ID=$collection_id in $CONFIG to pin it"
        fi
        SETUP_COLLECTION=$collection_id
    fi
    SETUP_ROOT=$root_id
}

setup_summary() {
    step "summary"
    info "discovery:   $LOCAL_URL/taxii2/"
    info "API root:    $LOCAL_URL/taxii2/$SETUP_ROOT/"
    if [[ -n $SETUP_COLLECTION ]]; then
        info "objects:     $LOCAL_URL/taxii2/$SETUP_ROOT/collections/$SETUP_COLLECTION/objects/"
    fi
    info "account:     $LOCAL_USER (password: LOCAL_PASSWORD)"
    if is_yes "$TLS"; then
        info "certificate: $TLS_CERT (curl --cacert $TLS_CERT ...)"
    fi
}

cmd_install() {
    local force=no
    while (( $# )); do
        case $1 in
            --force) force=yes ;;
            *) usage_error "install: unknown argument $1" ;;
        esac
        shift
    done
    lock
    need_side local
    preflight
    install_packages
    create_user_and_dirs
    install_venv "$force"
    install_tls
    write_server_config
    write_unit
    restart_service
    do_setup
    check_local
    if (( CHECK_FAILED )); then
        die "installed, but $CHECK_FAILED check(s) failed"
    fi
    setup_summary
}

cmd_setup() {
    (( $# == 0 )) || usage_error "setup takes no argument"
    lock
    if [[ ! -f $SERVER_YML || ! -x $VENV/bin/python ]]; then
        die "OpenTAXII is not installed" "run: $0 install"
    fi
    do_setup
    check_local
    if (( CHECK_FAILED )); then
        die "$CHECK_FAILED check(s) failed"
    fi
    setup_summary
}

# local_root_id: LOCAL_ROOT_ID, else the default root from the database.
local_root_id() {
    if [[ -n $LOCAL_ROOT_ID ]]; then
        echo "$LOCAL_ROOT_ID"
        return 0
    fi
    server_py roots || return 1
    awk '$2 == "yes" {print $1; exit}' "$TMP/server.out"
}

cmd_collection_add() {
    local title="" description="" id="" alias="" public=$LOCAL_COLLECTION_PUBLIC
    local public_write=$LOCAL_COLLECTION_PUBLIC_WRITE positional=() root_id collection_id
    while (( $# )); do
        case $1 in
            --id) id=${2:?--id needs a UUID}; shift ;;
            --alias) alias=${2:?--alias needs a value}; shift ;;
            --public) public=yes ;;
            --public-write) public_write=yes ;;
            -*) usage_error "collection-add: unknown option $1" ;;
            *) positional+=("$1") ;;
        esac
        shift
    done
    title=${positional[0]:-$LOCAL_COLLECTION_TITLE}
    description=${positional[1]:-$LOCAL_COLLECTION_DESCRIPTION}
    if [[ -z $title ]]; then usage_error "collection-add needs a TITLE"; fi
    if [[ -n $id ]] && ! is_uuid "$id"; then usage_error "--id must be a UUID"; fi
    lock
    step "collection"
    root_id=$(local_root_id) || exit 1
    if [[ -z $root_id ]]; then
        die "no API root" "run: $0 setup"
    fi
    server_py collection-add "$root_id" "$id" "$title" "$description" "$alias" "$public" "$public_write" || exit 1
    read -r collection_id _ <"$TMP/server.out"
    ok "collection '$title' created: $collection_id"
    info "objects URL: $LOCAL_URL/taxii2/$root_id/collections/$collection_id/objects/"
    info "to use it with copy/pull/push, set LOCAL_COLLECTION_ID=$collection_id in $CONFIG"
}

# ---------------------------------------------------------------------------
# Moving objects
# ---------------------------------------------------------------------------

PULL_LIMIT=""
PULL_ADDED_AFTER=""
PULL_NEXT=""
PULL_MAX_PAGES=0
PULL_MATCH=()
PULL_FULL=0
PULL_COMPLETE=0
PRECHECK=0
COPY_OPTION=""
SKIP_REFUSED_OPTION=""
SKIP_KNOWN=0
STRICT=0
REJECTS=""
REFUSED_INDEX=""
STATE_OK=""
WM_FILE="" WM_KEY="" WM_SAVED="" WM_BASE="" WM_SAVE=0 WM_MOVED=0 WM_DATE=""
WM_STAMPS=()
TOTAL_PAGES=0
TOTAL_PULLED=0
TOTAL_OK=0
TOTAL_FAILED=0
TOTAL_PENDING=0
TOTAL_SKIPPED=0
TOTAL_PRESENT=0

# parse_pull_options ARGS...: sets PULL_* and leaves the rest in REST.
# COPY_OPTION: the last option given that only sync and copy take.
parse_pull_options() {
    local decoded
    REST=()
    PULL_LIMIT=$PAGE_LIMIT
    while (( $# )); do
        case $1 in
            --limit) PULL_LIMIT=${2:?--limit needs a number}; shift ;;
            --added-after) PULL_ADDED_AFTER=${2:?--added-after needs a timestamp}; shift ;;
            --next) PULL_NEXT=${2:?--next needs a token}; shift ;;
            --strict) STRICT=1 ;;
            --max-pages) PULL_MAX_PAGES=${2:?--max-pages needs a number}; shift ;;
            --match)
                [[ ${2:-} == *=* ]] || usage_error "--match needs FIELD=VALUE, e.g. type=indicator"
                PULL_MATCH+=("$2"); shift ;;
            --full) PULL_FULL=1 COPY_OPTION=$1 ;;
            --precheck) PRECHECK=1 COPY_OPTION=$1 ;;
            --skip-refused) SKIP_REFUSED=yes SKIP_REFUSED_OPTION=$1 COPY_OPTION=$1 ;;
            --retry-refused) SKIP_REFUSED=no SKIP_REFUSED_OPTION=$1 COPY_OPTION=$1 ;;
            --*) usage_error "unknown option $1" ;;
            *) REST+=("$1") ;;
        esac
        shift
    done
    if [[ -n $PULL_LIMIT && ! $PULL_LIMIT =~ ^[1-9][0-9]*$ ]]; then usage_error "--limit must be a positive number"; fi
    if [[ ! $PULL_MAX_PAGES =~ ^[0-9]+$ ]]; then usage_error "--max-pages must be a number"; fi
    if [[ -n $PULL_ADDED_AFTER ]]; then
        PULL_ADDED_AFTER=$(taxii_py stamp "$PULL_ADDED_AFTER") \
            || usage_error "--added-after needs a timestamp such as 2026-01-31T00:00:00Z"
    fi
    if (( PULL_FULL )) && [[ -n $PULL_ADDED_AFTER ]]; then usage_error "--full and --added-after exclude each other"; fi
    # A token copied from a request URL has = as %3D, or as %253D when that
    # URL already held an encoded token: the request would encode it once more.
    # OpenTAXII and OpenCTI send base64 tokens, which never hold %.
    while [[ $PULL_NEXT =~ %[0-9A-Fa-f]{2} ]]; do
        decoded=$("$PYTHON" -c 'import sys, urllib.parse; print(urllib.parse.unquote(sys.argv[1]))' "$PULL_NEXT")
        if [[ $decoded == "$PULL_NEXT" ]]; then break; fi
        PULL_NEXT=$decoded
    done
}

# client_pull_args: copy/pull options for client.py, in CLIENT_ARGS.
client_pull_args() {
    local m
    CLIENT_ARGS=()
    if [[ -n $PULL_LIMIT ]]; then CLIENT_ARGS+=(--limit "$PULL_LIMIT"); fi
    if [[ -n $PULL_ADDED_AFTER ]]; then CLIENT_ARGS+=(--added-after "$PULL_ADDED_AFTER"); fi
    if [[ -n $PULL_NEXT ]]; then CLIENT_ARGS+=(--next "$PULL_NEXT"); fi
    if (( PULL_MAX_PAGES > 0 )); then CLIENT_ARGS+=(--max-pages "$PULL_MAX_PAGES"); fi
    for m in "${PULL_MATCH[@]}"; do CLIENT_ARGS+=(--match "$m"); done
    if (( STRICT )); then CLIENT_ARGS+=(--strict); fi
    CLIENT_ARGS+=(--rejects "${LOG%.log}-rejected.jsonl")
    if [[ -n $REFUSED_INDEX ]]; then CLIENT_ARGS+=(--refused "$REFUSED_INDEX"); fi
    if (( SKIP_KNOWN )); then CLIENT_ARGS+=(--skip-refused); fi
    if (( PRECHECK )); then CLIENT_ARGS+=(--precheck); fi
}

# pull_option_args: the options of this run, for the resume command.
pull_option_args() {
    local m
    if [[ -n $PULL_LIMIT && $PULL_LIMIT != "$PAGE_LIMIT" ]]; then printf ' --limit %s' "$PULL_LIMIT"; fi
    if [[ -n $PULL_ADDED_AFTER ]]; then printf ' --added-after %q' "$PULL_ADDED_AFTER"; fi
    for m in "${PULL_MATCH[@]}"; do printf ' --match %q' "$m"; done
    if (( PULL_FULL )); then printf ' --full'; fi
    if [[ -n $SKIP_REFUSED_OPTION ]]; then printf ' %s' "$SKIP_REFUSED_OPTION"; fi
    if (( PRECHECK )); then printf ' --precheck'; fi
}

# open_state: STATE_DIR exists and is writable; when it cannot be, use one
# in the home directory of the user.
open_state() {
    if [[ -n $STATE_OK ]]; then return 0; fi
    if ! mkdir -p "$STATE_DIR" 2>/dev/null || [[ ! -w $STATE_DIR ]]; then
        local fallback=${XDG_STATE_HOME:-$HOME/.local/state}/opentaxii-ctl/state
        warn "cannot write to $STATE_DIR: transfer state goes to $fallback"
        STATE_DIR=$fallback
        mkdir -p "$STATE_DIR"
    fi
    chmod 0700 "$STATE_DIR"
    STATE_OK=1
}

# state_file KIND KEY: path of the KIND state file for KEY in STATE_DIR.
state_file() {
    printf '%s/%s-%s' "$STATE_DIR" "$1" "$(printf '%s' "$2" | sha256sum | cut -c1-16)"
}

# response_header NAME: a header of the last curl response, or nothing.
response_header() {
    grep -i "^$1:" "$TMP/headers" | tail -n 1 | sed 's/^[^:]*:[[:space:]]*//' | tr -d '\r' || true
}

# collection_empty SIDE: 0 when the collection holds no object; 1 when it
# holds some or cannot be read.
collection_empty() {
    if ! fetch "$1" objects1 "${COLLECTION_ID[$1]}"; then
        detail "cannot read the $1 collection to see whether it is empty"
        return 1
    fi
    [[ $(taxii_py first-id "$TMP/body" 2>/dev/null) == - ]]
}

# plan_watermark SRC DST: where this copy starts (PULL_ADDED_AFTER) and
# whether its end may move the watermark (WM_*). One watermark per source
# collection, destination collection and set of --match filters.
plan_watermark() {
    local src=$1 dst=$2 m
    WM_KEY="source=${COLLECTION_URL[$src]}"$'\n'"destination=${COLLECTION_URL[$dst]}"
    while IFS= read -r m; do
        if [[ -n $m ]]; then WM_KEY+=$'\n'"match=$m"; fi
    done < <(printf '%s\n' "${PULL_MATCH[@]}" | LC_ALL=C sort)
    WM_FILE=$(state_file watermark "$WM_KEY")
    WM_SAVED=""
    if [[ -f $WM_FILE ]]; then
        WM_SAVED=$(sed -n 's/^added_after=//p' "$WM_FILE" | tail -n 1)
    fi
    WM_BASE=$WM_SAVED WM_SAVE=1
    detail "watermark file: $WM_FILE (${WM_SAVED:-empty})"
    if (( PULL_FULL )); then
        WM_BASE=""
        info "--full: reading every object${WM_SAVED:+ (ignoring the watermark $WM_SAVED)}"
    elif [[ -n $PULL_ADDED_AFTER ]]; then
        if [[ -n $WM_SAVED && $PULL_ADDED_AFTER > $WM_SAVED ]]; then
            WM_SAVE=0
            info "--added-after is later than the watermark ($WM_SAVED): this run leaves it as it is"
        fi
    elif [[ -z $WM_SAVED ]]; then
        info "first copy of this collection: reading every object"
    elif collection_empty "$dst"; then
        warn "the $dst collection is empty, yet objects up to $WM_SAVED were copied before (purged or recreated?): reading every object"
        WM_BASE=""
    else
        PULL_ADDED_AFTER=$WM_SAVED
        info "incremental: objects added to $src after $WM_SAVED (--full reads every object)"
    fi
}

# save_watermark: after a copy that read every page, remember where the
# next one starts.
save_watermark() {
    local new
    if (( ! WM_SAVE )); then return 0; fi
    if (( ! PULL_COMPLETE )); then
        info "watermark unchanged: this run did not read every page"
        return 0
    fi
    new=$(taxii_py watermark "${WM_BASE:--}" "$TOTAL_PULLED" "${WM_DATE:--}" "${WM_STAMPS[@]}")
    if [[ -z $new || $new == "$WM_SAVED" ]]; then
        detail "watermark unchanged (${WM_SAVED:-none})"
        return 0
    fi
    {
        printf '# opentaxii-ctl watermark: sync and copy read objects added after added_after.\n'
        printf '# Delete this file, or run with --full, to read every object again.\n'
        printf '%s\n' "$WM_KEY"
        printf 'added_after=%s\n' "$new"
        printf 'saved=%(%F %T %z)T by %s\n' -1 "$COMMAND"
    } >"$WM_FILE.tmp"
    mv -f "$WM_FILE.tmp" "$WM_FILE"
    WM_MOVED=1
    ok "watermark: the next sync reads objects added after $new"
}

check_side_name() {
    case $1 in
        local | remote) ;;
        *) usage_error "expected local or remote, not '$1'" ;;
    esac
}

# retry_limit RETRY: the page size for RETRY (0: first try) of a page of
# PULL_LIMIT objects: PULL_LIMIT less 20% of it (rounded up) per retry, never
# under 10% of it (rounded up, so at least 1): 100 gives 80, 60, 40, 20, 10.
retry_limit() {
    local limit=$((PULL_LIMIT - $1 * ((PULL_LIMIT + 4) / 5))) floor=$(((PULL_LIMIT + 9) / 10))
    echo $((limit < floor ? floor : limit))
}

# pull_pages SRC RESUME_PREFIX CALLBACK ARGS...: GET every page of the SRC
# collection; call CALLBACK ARGS ENVELOPE_FILE PAGE for each non-empty page.
pull_pages() {
    local src=$1 resume=$2
    shift 2
    local url="${COLLECTION_URL[$src]}objects/" page=0 next=$PULL_NEXT retries=0 why pause when smaller
    local count more types new_next m summary stamp
    while :; do
        page=$((page + 1))
        RESUME_HINT="$resume${next:+ --next '$next'}"
        QUERY=()
        if [[ -n $PULL_LIMIT ]]; then QUERY+=("limit=$(retry_limit "$retries")"); fi
        if [[ -n $PULL_ADDED_AFTER ]]; then QUERY+=("added_after=$PULL_ADDED_AFTER"); fi
        for m in "${PULL_MATCH[@]}"; do QUERY+=("match[${m%%=*}]=${m#*=}"); done
        if [[ -n $next ]]; then QUERY+=("next=$next"); fi
        http "$src" GET "$url"
        if [[ $HTTP_CODE != 200 ]]; then
            pause=${SERVER_DOWN_PAUSES[retries]:-}
            case $HTTP_CODE in
                502) why="HTTP 502 (bad gateway)" ;;
                503) why="HTTP 503 (service unavailable)" ;;
                504) why="HTTP 504 (gateway timeout)" pause=${SLOW_PAGE_PAUSES[retries]:-} ;;
                *) why="" ;;
            esac
            if [[ $HTTP_ERR == *"Operation timed out"* ]]; then
                why="no answer within ${HTTP_TIMEOUT}s" pause=${SLOW_PAGE_PAUSES[retries]:-}
            fi
            if [[ -n $why ]] && (( retries < ${#SERVER_DOWN_PAUSES[@]} )); then
                retries=$((retries + 1))
                when="in ${pause}s"
                if ((pause == 0)); then when="now"; fi
                smaller=""
                if [[ -n $PULL_LIMIT ]]; then smaller=" with limit $(retry_limit "$retries")"; fi
                warn "page $page: $why from $src: asking again $when$smaller ($retries/${#SERVER_DOWN_PAUSES[@]})"
                sleep "$pause"
                page=$((page - 1))
                continue
            fi
            http_fail "$src" "page $page: pull from $src"
            exit 1
        fi
        retries=0
        stamp=$(response_header X-TAXII-Date-Added-Last)
        if [[ -n $stamp ]]; then WM_STAMPS+=("$stamp"); fi
        if [[ -z $WM_DATE ]]; then WM_DATE=$(response_header Date); fi
        if ! taxii_py page "$TMP/body" "$TMP/envelope.json" >"$TMP/page"; then
            err "page $page: cannot read the answer of the $src server"
            exit 1
        fi
        read -r count more types new_next <"$TMP/page" || true
        TOTAL_PAGES=$page
        TOTAL_PULLED=$((TOTAL_PULLED + count))
        summary=""
        if [[ $types != - ]]; then summary=": $types"; fi
        info "page $page: $count objects from $src in $(secs "$HTTP_TIME") ($(human_size "$HTTP_DOWN"))$summary"
        detail "page $page: more=$more next=$new_next"
        if (( count > 0 )); then
            "$@" "$TMP/envelope.json" "page $page"
        fi
        if [[ $more != yes ]]; then
            PULL_COMPLETE=1
            break
        fi
        if [[ $new_next == - ]]; then
            warn "the $src server says there are more objects but sent no 'next' token: stopping"
            break
        fi
        if [[ $new_next == "$next" ]]; then
            warn "the $src server sent the same 'next' token twice: stopping"
            break
        fi
        next=$new_next
        if (( PULL_MAX_PAGES > 0 && page >= PULL_MAX_PAGES )); then
            info "stopping after $page pages (--max-pages)"
            info "continue with: $resume --next '$next'"
            break
        fi
    done
    RESUME_HINT=""
}

# read_status: parse the TAXII status in $TMP/body into ST_*, add to totals.
read_status() {
    ST_STATUS="?" ST_OK=0 ST_FAILED=0 ST_PENDING=0 ST_JOB="-"
    if ! taxii_py status "$TMP/body" >"$TMP/status"; then
        return 1
    fi
    read -r ST_STATUS ST_OK ST_FAILED ST_PENDING ST_JOB <"$TMP/status" || true
    TOTAL_OK=$((TOTAL_OK + ST_OK))
    TOTAL_FAILED=$((TOTAL_FAILED + ST_FAILED))
    TOTAL_PENDING=$((TOTAL_PENDING + ST_PENDING))
}

# push_envelope DST FILE LABEL: POST one envelope, report the status. With
# SKIP_KNOWN, objects refused in earlier runs are left out of FILE first.
push_envelope() {
    local dst=$1 file=$2 label=$3 id message skipped kept
    if (( SKIP_KNOWN )) && [[ -s $REFUSED_INDEX ]]; then
        taxii_py refused-skip "$REFUSED_INDEX" "$file" >"$TMP/skip" || die "$label: cannot read the page"
        read -r skipped kept <"$TMP/skip"
        if (( skipped > 0 )); then
            TOTAL_SKIPPED=$((TOTAL_SKIPPED + skipped))
            info "$label: skipped $skipped objects $dst refused in an earlier run"
            if (( kept == 0 )); then return 0; fi
        fi
    fi
    http "$dst" POST "${COLLECTION_URL[$dst]}objects/" "$file"
    case $HTTP_CODE in
        200 | 201 | 202) ;;
        400 | 422)
            if (( STRICT )); then
                http_fail "$dst" "$label: push to $dst"
                hint "without --strict, the script retries the page object by object and skips the invalid ones"
                exit 1
            fi
            warn "$(http_problem "$dst" "$label: push to $dst")"
            isolate_rejected "$dst" "$file" "$label"
            return 0 ;;
        *)
            http_fail "$dst" "$label: push to $dst"
            exit 1 ;;
    esac
    if ! read_status; then
        warn "$label: the $dst server accepted the request (HTTP $HTTP_CODE) but its answer is not a TAXII status"
        return 0
    fi
    if [[ -n $REFUSED_INDEX ]] && { [[ -s $REFUSED_INDEX ]] || (( ST_FAILED > 0 )); }; then
        taxii_py refused-record "$REFUSED_INDEX" "$TMP/body" "$file" \
            || warn "$label: cannot update the list of refused objects $REFUSED_INDEX"
    fi
    if (( ST_FAILED > 0 )); then
        warn "$label: $dst accepted $ST_OK, refused $ST_FAILED, pending $ST_PENDING (status $ST_STATUS, $(secs "$HTTP_TIME"))"
        while read -r id message; do
            warn "  refused $id: $message"
        done < <(tail -n +2 "$TMP/status")
    else
        ok "$label: $dst accepted $ST_OK, pending $ST_PENDING (status $ST_STATUS, $(secs "$HTTP_TIME"))"
    fi
    detail "$label: status id $ST_JOB"
}

# isolate_rejected DST FILE LABEL: the server refused the whole envelope;
# push its objects one at a time, keep the refused ones in $REJECTS.
isolate_rejected() {
    local dst=$1 file=$2 label=$3 dir="$TMP/single" count one id message accepted=0 refused=0
    local -a pushed=()
    rm -rf "$dir"
    taxii_py split "$file" "$dir" 1 >"$TMP/split" || die "$label: cannot split the page"
    read -r count _ <"$TMP/split" || true
    REJECTS=${REJECTS:-${LOG%.log}-rejected.jsonl}
    warn "$label: retrying its $count objects one by one to find the invalid ones"
    for one in "$dir"/chunk-*.json; do
        http "$dst" POST "${COLLECTION_URL[$dst]}objects/" "$one"
        case $HTTP_CODE in
            200 | 201 | 202)
                read_status || true
                pushed+=("$one")
                accepted=$((accepted + ST_OK)) ;;
            400 | 422)
                id=$(taxii_py first-id "$one")
                message=$(taxii_py error "$TMP/body")
                warn "  refused $id: $message"
                cat "$one" >>"$REJECTS"
                printf '\n' >>"$REJECTS"
                if [[ -n $REFUSED_INDEX ]]; then
                    taxii_py refused-add "$REFUSED_INDEX" "$one" "$message" \
                        || warn "  cannot add $id to the list of refused objects $REFUSED_INDEX"
                fi
                refused=$((refused + 1))
                TOTAL_FAILED=$((TOTAL_FAILED + 1)) ;;
            *)
                http_fail "$dst" "$label: push of one object to $dst"
                exit 1 ;;
        esac
    done
    if [[ -s $REFUSED_INDEX ]] && (( ${#pushed[@]} )); then
        taxii_py refused-record "$REFUSED_INDEX" - "${pushed[@]}" \
            || warn "$label: cannot update the list of refused objects $REFUSED_INDEX"
    fi
    warn "$label: $dst accepted $accepted, refused $refused (saved to $REJECTS)"
}

transfer_summary() {
    step "summary"
    info "$TOTAL_PAGES ${2:-pages}, $TOTAL_PULLED objects read"
    if [[ $1 == push ]]; then
        if (( TOTAL_PRESENT > 0 )); then
            info "$TOTAL_PRESENT already in the destination (--precheck): not sent"
        fi
        if (( TOTAL_SKIPPED > 0 )); then
            info "$TOTAL_SKIPPED skipped: refused in an earlier run (--retry-refused sends them again)"
        fi
        if (( TOTAL_FAILED > 0 )); then
            warn "$TOTAL_OK accepted, $TOTAL_FAILED refused, $TOTAL_PENDING pending"
            if [[ -n $REJECTS ]]; then
                info "refused objects: $REJECTS (after fixing them: $0 push DST $REJECTS)"
            fi
            if (( WM_MOVED )); then
                info "the next sync starts after them: to try them again, push that file or use --full"
            fi
            die "some objects were refused: see the WARN lines above"
        fi
        ok "$TOTAL_OK accepted, $TOTAL_PENDING pending"
    fi
}

cmd_copy() {
    local src dst
    parse_pull_options "$@"
    (( ${#REST[@]} == 2 )) || usage_error "copy needs SRC and DST (local or remote)"
    src=${REST[0]} dst=${REST[1]}
    check_side_name "$src"
    check_side_name "$dst"
    [[ $src != "$dst" ]] || usage_error "SRC and DST must differ"
    need_side "$src"
    need_side "$dst"
    step "collections"
    resolve_collection "$src" || exit 1
    resolve_collection "$dst" || exit 1
    collection_access "$src" read || exit 1
    collection_access "$dst" write || exit 1
    step "copy $src to $dst"
    open_state
    plan_watermark "$src" "$dst"
    REFUSED_INDEX=$(state_file "refused-${COLLECTION_ID[$dst]}" "${COLLECTION_URL[$dst]}")
    if is_yes "$SKIP_REFUSED"; then SKIP_KNOWN=1; fi
    if use_client "$src" && use_client "$dst"; then
        info "TAXII requests through: TAXII client misp-cabby $CLIENT_OK"
        client_pull_args
        client_transfer "$0 copy $src $dst$(pull_option_args)" "${CLIENT_ARGS[@]}" \
            --src "$src" --src-root "${ROOT_URL[$src]}" --src-collection "${COLLECTION_ID[$src]}" \
            --dst "$dst" --dst-root "${ROOT_URL[$dst]}" --dst-collection "${COLLECTION_ID[$dst]}"
    else
        info "TAXII requests through: curl"
        if (( PRECHECK )); then warn "--precheck works with the TAXII client only: ignored"; fi
        pull_pages "$src" "$0 copy $src $dst$(pull_option_args)" push_envelope "$dst"
    fi
    save_watermark
    transfer_summary push
}

cmd_sync() {
    cmd_copy remote local "$@"
}

append_envelope() {
    cat "$2" >>"$1"
    printf '\n' >>"$1"
}

cmd_pull() {
    local src out
    parse_pull_options "$@"
    (( ${#REST[@]} >= 1 && ${#REST[@]} <= 2 )) || usage_error "pull needs SRC (local or remote) and an optional FILE"
    [[ -z $COPY_OPTION ]] || usage_error "$COPY_OPTION only applies to sync and copy"
    src=${REST[0]} out=${REST[1]:--}
    check_side_name "$src"
    need_side "$src"
    if [[ $out == - ]]; then
        out=/dev/stdout
    elif [[ -z $PULL_NEXT ]]; then
        : >"$out"
    else
        info "--next given: appending to $out"
    fi
    step "collection"
    resolve_collection "$src" || exit 1
    collection_access "$src" read || exit 1
    step "pull from $src"
    if use_client "$src"; then
        info "TAXII requests through: TAXII client misp-cabby $CLIENT_OK"
        client_pull_args
        if [[ $out == /dev/stdout ]]; then
            # The client's stdout carries its progress events: give it ours
            # as another file descriptor.
            exec {PULL_FD}>&1
            CLIENT_ARGS+=(--out-fd "$PULL_FD")
        else
            CLIENT_ARGS+=(--out "$out")
        fi
        client_transfer "$0 pull $src ${REST[1]:-}$(pull_option_args)" "${CLIENT_ARGS[@]}" \
            --src "$src" --src-root "${ROOT_URL[$src]}" --src-collection "${COLLECTION_ID[$src]}"
    else
        info "TAXII requests through: curl"
        pull_pages "$src" "$0 pull $src ${REST[1]:-}$(pull_option_args)" append_envelope "$out"
    fi
    transfer_summary pull
    if [[ $out != /dev/stdout ]]; then
        ok "saved to $out (one envelope per line, $(human_size "$(stat -c %s "$out" 2>/dev/null || wc -c <"$out")"))"
    fi
}

cmd_push() {
    local dst file batch=$PUSH_BATCH start=1 rest=() chunks objects chunk number=0
    while (( $# )); do
        case $1 in
            --batch) batch=${2:?--batch needs a number}; shift ;;
            --start) start=${2:?--start needs a number}; shift ;;
            --strict) STRICT=1 ;;
            --*) usage_error "push: unknown option $1" ;;
            *) rest+=("$1") ;;
        esac
        shift
    done
    (( ${#rest[@]} == 2 )) || usage_error "push needs DST (local or remote) and FILE"
    dst=${rest[0]} file=${rest[1]}
    check_side_name "$dst"
    [[ -r $file ]] || usage_error "cannot read $file"
    [[ $batch =~ ^[1-9][0-9]*$ ]] || usage_error "--batch must be a positive number"
    [[ $start =~ ^[1-9][0-9]*$ ]] || usage_error "--start must be a positive number"
    need_side "$dst"
    step "read $file"
    taxii_py split "$file" "$TMP/chunks" "$batch" >"$TMP/split" || die "cannot read $file"
    read -r chunks objects <"$TMP/split"
    info "$objects objects in $chunks batches of up to $batch"
    step "collection"
    resolve_collection "$dst" || exit 1
    collection_access "$dst" write || exit 1
    step "push to $dst"
    open_state
    REFUSED_INDEX=$(state_file "refused-${COLLECTION_ID[$dst]}" "${COLLECTION_URL[$dst]}")
    if use_client "$dst"; then
        info "TAXII requests through: TAXII client misp-cabby $CLIENT_OK"
        local -a strict=()
        if (( STRICT )); then strict=(--strict); fi
        client_transfer "$0 push $dst $file --batch $batch" --chunks "$TMP/chunks" --start "$start" \
            "${strict[@]}" --rejects "${LOG%.log}-rejected.jsonl" --refused "$REFUSED_INDEX" \
            --dst "$dst" --dst-root "${ROOT_URL[$dst]}" --dst-collection "${COLLECTION_ID[$dst]}"
        TOTAL_PULLED=$objects
        transfer_summary push batches
        return 0
    fi
    info "TAXII requests through: curl"
    for chunk in "$TMP"/chunks/chunk-*.json; do
        [[ -e $chunk ]] || break
        number=$((number + 1))
        if (( number < start )); then continue; fi
        RESUME_HINT="$0 push $dst $file --batch $batch --start $number"
        TOTAL_PAGES=$number
        push_envelope "$dst" "$chunk" "batch $number/$chunks"
    done
    RESUME_HINT=""
    TOTAL_PULLED=$objects
    transfer_summary push batches
}

cmd_collections() {
    local what=${1:-all} side root_id id count public public_write title can_read can_write
    case $what in local | remote | all) ;; *) usage_error "collections takes local, remote or all" ;; esac
    if [[ $what == local || $what == all ]]; then
        step "local collections"
        if (( EUID == 0 )) && [[ -x $VENV/bin/python ]]; then
            root_id=$(local_root_id) || exit 1
            server_py collections "$root_id" || exit 1
            info "API root $LOCAL_URL/taxii2/$root_id/"
            printf '%-36s %8s %-6s %-12s %s\n' ID OBJECTS PUBLIC PUBLIC-WRITE TITLE
            while read -r id count public public_write title; do
                printf '%-36s %8s %-6s %-12s %s\n' "$id" "$count" "$public" "$public_write" "$title"
            done <"$TMP/server.out"
        else
            need_side local
            resolve_root local || exit 1
            if ! fetch local collections; then
                fetch_fail local "list local collections"
                exit 1
            fi
            info "API root ${ROOT_URL[local]}"
            print_collections
        fi
    fi
    if [[ $what == remote || ( $what == all && -n $REMOTE_URL ) ]]; then
        step "remote collections"
        need_side remote
        resolve_root remote
        if ! fetch remote collections; then
            fetch_fail remote "list remote collections"
            exit 1
        fi
        info "API root $REMOTE_URL"
        print_collections
    fi
}

print_collections() {
    local id can_read can_write title
    taxii_py collections "$TMP/body" >"$TMP/collections" || exit 1
    printf '%-36s %-4s %-5s %s\n' ID READ WRITE TITLE
    while read -r id can_read can_write title; do
        printf '%-36s %-4s %-5s %s\n' "$id" "$can_read" "$can_write" "$title"
    done <"$TMP/collections"
}

# ---------------------------------------------------------------------------
# Service and maintenance
# ---------------------------------------------------------------------------

cmd_status() {
    local state enabled since pid memory versions root_id id count public public_write title
    local default opentaxii gunicorn python
    step "service"
    if [[ ! -f $UNIT_FILE ]]; then
        warn "$SERVICE_NAME is not installed ($UNIT_FILE missing)"
        return 0
    fi
    state=$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)
    enabled=$(systemctl is-enabled "$SERVICE_NAME" 2>/dev/null || true)
    since=$(systemctl show -p ActiveEnterTimestamp --value "$SERVICE_NAME")
    pid=$(systemctl show -p MainPID --value "$SERVICE_NAME")
    memory=$(systemctl show -p MemoryCurrent --value "$SERVICE_NAME")
    if [[ $state == active ]]; then
        ok "$SERVICE_NAME: active since $since, PID $pid, memory $(human_size "${memory/#[^0-9]*/0}"), $enabled at boot"
    else
        warn "$SERVICE_NAME: $state, $enabled at boot"
    fi
    if [[ -x $VENV/bin/python ]]; then
        versions=$("$VENV/bin/python" -c 'import sys; from importlib.metadata import version as v; print(v("misp-opentaxii"), v("gunicorn"), "%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || echo "? ? ?")
        read -r opentaxii gunicorn python <<<"$versions"
        info "misp-opentaxii $opentaxii, gunicorn $gunicorn, Python $python, script $CTL_VERSION"
    fi
    if [[ $CLIENT_MODE == curl ]]; then
        info "TAXII requests: curl (TAXII_CLIENT=$TAXII_CLIENT)"
    elif [[ -x $ENV_DIR/bin/python ]] && "$ENV_DIR/bin/python" -c 'import cabby.client21' >/dev/null 2>&1; then
        info "TAXII client: misp-cabby $("$ENV_DIR/bin/python" -c 'from importlib.metadata import version; print(version("misp-cabby"))') in $ENV_DIR"
    else
        warn "TAXII client: not installed in $ENV_DIR (run $SETUP_ENV)"
    fi
    if is_yes "$TLS" && [[ -f $TLS_CERT ]]; then
        info "TLS certificate $TLS_CERT: $(openssl x509 -noout -enddate -in "$TLS_CERT" | sed 's/notAfter=/valid until /')"
    fi
    http local-anon GET "$LOCAL_URL/management/health"
    if [[ $HTTP_CODE == 200 ]]; then
        ok "health $LOCAL_URL: HTTP 200 in $(secs "$HTTP_TIME")"
    else
        http_fail local-anon "health"
    fi
    if [[ -d $DATA_DIR ]]; then
        info "data: $(du -sh "$DATA_DIR" | cut -f1) in $DATA_DIR"
    fi

    step "content"
    server_py roots || exit 1
    if [[ ! -s $TMP/server.out ]]; then
        warn "no API root: run $0 setup"
        return 0
    fi
    cp "$TMP/server.out" "$TMP/roots"
    while read -r root_id default public title; do
        info "API root $root_id '$title' (default: $default, public: $public)"
        server_py collections "$root_id" || exit 1
        while read -r id count public public_write title; do
            info "  collection $id '$title': $count objects (public: $public, public write: $public_write)"
        done <"$TMP/server.out"
    done <"$TMP/roots"
}

cmd_logs() {
    local follow=() lines=100
    while (( $# )); do
        case $1 in
            -f | --follow) follow=(-f) ;;
            [0-9]*) lines=$1 ;;
            *) usage_error "logs: unknown argument $1" ;;
        esac
        shift
    done
    exec journalctl -u "$SERVICE_NAME" -n "$lines" --no-pager -o short-iso "${follow[@]}"
}

cmd_start() {
    lock
    restart_service
}

cmd_restart() {
    lock
    restart_service
}

cmd_stop() {
    lock
    step "stop"
    run "stop $SERVICE_NAME" systemctl stop "$SERVICE_NAME"
    ok "$SERVICE_NAME stopped (it starts again at boot; '$0 uninstall' removes it)"
}

make_backup() {
    local stamp stage out file
    step "backup"
    printf -v stamp '%(%Y%m%d-%H%M%S)T' -1
    stage="$TMP/backup/opentaxii-backup-$stamp"
    out="$BACKUP_DIR/opentaxii-backup-$stamp.tar.gz"
    mkdir -p "$stage/data" "$BACKUP_DIR"
    if [[ -d $CONF_DIR ]]; then
        cp -a "$CONF_DIR" "$stage/conf"
    fi
    cp -p "$CONFIG" "$stage/opentaxii-ctl.conf"
    if [[ -d $STATE_DIR ]]; then
        cp -a "$STATE_DIR" "$stage/state"
    fi
    if [[ -d $DATA_DIR ]]; then
        for file in "$DATA_DIR"/* "$DATA_DIR"/.[!.]*; do
            [[ -e $file ]] || continue
            if [[ $file == *.db ]]; then
                # Consistent copy even while the server writes.
                taxii_py sqlite-backup "$file" "$stage/data/${file##*/}" || die "cannot back up $file"
            else
                cp -a "$file" "$stage/data/"
            fi
        done
    fi
    if [[ $AUTH_DB_URL != sqlite* || $DATA_DB_URL != sqlite* ]]; then
        warn "the databases are not SQLite files: back them up with the database tools (mysqldump, pg_dump)"
    fi
    tar -czf "$out" -C "$TMP/backup" "opentaxii-backup-$stamp"
    chmod 0600 "$out"
    ok "backup: $out ($(du -h "$out" | cut -f1))"
    info "restore: tar -xzf $out, then copy conf/ to $CONF_DIR, data/ to $DATA_DIR and state/ to $STATE_DIR"
}

cmd_backup() {
    lock
    make_backup
}

remove_service() {
    step "remove service"
    if [[ -f $UNIT_FILE ]] || systemctl cat "$SERVICE_NAME" >/dev/null 2>&1; then
        try_run systemctl disable --now "$SERVICE_NAME" || warn "could not stop $SERVICE_NAME cleanly (see the log)"
        rm -f "$UNIT_FILE"
        run "systemctl daemon-reload" systemctl daemon-reload
        systemctl reset-failed "$SERVICE_NAME" >/dev/null 2>&1 || true
        ok "service $SERVICE_NAME stopped and removed"
    else
        ok "no $SERVICE_NAME service"
    fi
}

cmd_uninstall() {
    (( $# == 0 )) || usage_error "uninstall takes no argument"
    lock
    remove_service
    step "remove files"
    safe_rm "$INSTALL_DIR"
    info "kept: $CONF_DIR (configuration, TLS), $DATA_DIR (data), user $SERVICE_USER"
    info "'$0 install' reinstalls with the same data; '$0 purge' removes everything"
}

do_purge() {
    local backup=$1
    lock
    warn "purge deletes: service $SERVICE_NAME, $INSTALL_DIR, $CONF_DIR (configuration and TLS key), $DATA_DIR (all accounts, collections and objects), $STATE_DIR (sync watermarks), user $SERVICE_USER"
    if [[ $backup == no ]]; then
        warn "--no-backup: nothing will be kept"
    fi
    confirm "This cannot be undone." purge
    if [[ $backup == yes && ( -d $DATA_DIR || -d $CONF_DIR ) ]]; then
        make_backup
    fi
    remove_service
    step "remove files"
    safe_rm "$INSTALL_DIR"
    safe_rm "$CONF_DIR"
    safe_rm "$DATA_DIR"
    safe_rm "$STATE_DIR"
    if id -u "$SERVICE_USER" >/dev/null 2>&1; then
        run "delete user $SERVICE_USER" userdel "$SERVICE_USER"
    fi
    if [[ $AUTH_DB_URL != sqlite* || $DATA_DB_URL != sqlite* ]]; then
        warn "the external databases were not dropped: $(redact "$AUTH_DB_URL $DATA_DB_URL")"
    fi
    if [[ -e /tmp/auth.db || -e /tmp/data.db ]]; then
        info "/tmp/auth.db and /tmp/data.db are OpenTAXII defaults from commands run without OPENTAXII_CONFIG; delete them by hand if unused"
    fi
    info "kept: the run logs in $LOG_DIR, $CONFIG and the environment $ENV_DIR"
}

cmd_purge() {
    local backup=yes
    while (( $# )); do
        case $1 in
            --no-backup) backup=no ;;
            *) usage_error "purge: unknown argument $1" ;;
        esac
        shift
    done
    do_purge "$backup"
}

cmd_reinstall() {
    local purge=no backup=yes force=no
    while (( $# )); do
        case $1 in
            --purge) purge=yes ;;
            --no-backup) backup=no ;;
            --force) force=yes ;;
            *) usage_error "reinstall: unknown argument $1" ;;
        esac
        shift
    done
    lock
    need_side local
    if [[ $purge == yes ]]; then
        do_purge "$backup"
    else
        remove_service
        step "remove files"
        safe_rm "$INSTALL_DIR"
    fi
    if [[ $force == yes ]]; then
        cmd_install --force
    else
        cmd_install
    fi
}

cmd_config() {
    print_config
}

cmd_version() {
    echo "opentaxii-ctl $CTL_VERSION"
}

# ---------------------------------------------------------------------------
# Support report
# ---------------------------------------------------------------------------

section() {
    printf '\n===== %s =====\n' "$1"
}

# capture COMMAND...: output and exit code, never fails.
capture() {
    local rc=0
    printf '$ %s\n' "$*"
    "$@" 2>&1 || rc=$?
    if (( rc != 0 )); then printf '(exit code %d)\n' "$rc"; fi
    return 0
}

cmd_report() {
    local stamp out raw file
    printf -v stamp '%(%Y%m%d-%H%M%S)T' -1
    out="$LOG_DIR/report-$stamp.txt"
    raw="$TMP/report.txt"
    step "report"
    info "running a full check for the report"
    bash "$SCRIPT_PATH" -c "$CONFIG" check all >"$TMP/check.out" 2>&1 || true
    {
        section "opentaxii-ctl report"
        echo "date: $(date -Is)"
        echo "script: $SCRIPT_PATH, version $CTL_VERSION, sha256 $(sha256sum "$SCRIPT_PATH" | cut -c1-16)"
        echo "config: $CONFIG"

        section "system"
        capture cat /etc/os-release
        capture uname -a
        capture systemd-detect-virt
        capture nproc
        capture free -m
        capture df -h "${INSTALL_DIR%/*}" "${DATA_DIR%/*}" /tmp
        capture python3 --version
        echo "python helpers: $PYTHON"
        capture curl --version
        capture openssl version
        echo "bash $BASH_VERSION"
        capture ss -ltnp
        env | grep -i -E '^(https?|no)_proxy=' || echo "(no proxy variables)"

        section "effective configuration"
        print_config

        section "configuration file $CONFIG"
        cat "$CONFIG"

        section "installation"
        capture ls -la "$INSTALL_DIR" "$CONF_DIR" "$CONF_DIR/tls" "$DATA_DIR"
        capture id "$SERVICE_USER"
        if [[ -x $VENV/bin/pip ]]; then
            capture "$VENV/bin/python" --version
            capture "$VENV/bin/pip" list --disable-pip-version-check
        fi
        section "environment $ENV_DIR (TAXII_CLIENT=$TAXII_CLIENT, this run: $CLIENT_MODE)"
        if [[ -x $ENV_DIR/bin/pip ]]; then
            capture "$ENV_DIR/bin/python" --version
            capture "$ENV_DIR/bin/pip" list --disable-pip-version-check
        else
            echo "no virtualenv in $ENV_DIR: run $SETUP_ENV"
        fi
        section "$UNIT_FILE"
        capture cat "$UNIT_FILE"
        section "$SERVER_YML"
        capture cat "$SERVER_YML"
        section "TLS certificate"
        if [[ -f $TLS_CERT ]]; then
            capture openssl x509 -noout -subject -issuer -dates -ext subjectAltName -in "$TLS_CERT"
        else
            echo "no $TLS_CERT"
        fi
        capture ls -la /tmp/auth.db /tmp/data.db

        section "transfer state ($STATE_DIR)"
        capture ls -la "$STATE_DIR"
        for file in "$STATE_DIR"/watermark-*; do
            if [[ -f $file ]]; then printf -- '--- %s\n' "$file"; cat "$file"; fi
        done
        for file in "$STATE_DIR"/refused-*; do
            if [[ -f $file ]]; then printf -- '--- %s: %s refused objects\n' "$file" "$(wc -l <"$file")"; fi
        done

        section "service"
        capture systemctl status --no-pager -l -n 0 "$SERVICE_NAME"
        capture systemctl show -p ActiveState,SubState,Result,ExecMainStatus,NRestarts,ActiveEnterTimestamp "$SERVICE_NAME"
        section "journal (last 300 lines)"
        capture journalctl -u "$SERVICE_NAME" -n 300 --no-pager -o short-iso

        section "live check"
        cat "$TMP/check.out"

        section "recent runs"
        while IFS= read -r file; do
            printf '\n----- %s -----\n' "$file"
            tail -n 600 "$file"
            if [[ -f ${file%.log}.trace ]]; then
                printf '\n----- %s (last 400 lines) -----\n' "${file%.log}.trace"
                tail -n 400 "${file%.log}.trace"
            fi
        done < <(ls -1t "$LOG_DIR"/*-*.log 2>/dev/null | sed '/-report\.log$/d' | head -n 6)
    } >"$raw" 2>&1
    redact_stream <"$raw" >"$out"
    chmod 0600 "$out"
    ok "report: $out ($(human_size "$(wc -c <"$out")"))"
    info "secrets from the config are replaced by ***; skim it before sending"
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

usage() {
    cat <<EOF
opentaxii-ctl $CTL_VERSION - install, check and feed an OpenTAXII (TAXII 2.1) server

Usage: $PROG [options] COMMAND [arguments]

Options (anywhere on the line):
  -c, --config FILE   configuration (default: opentaxii-ctl.conf next to the
                      script, or \$OPENTAXII_CTL_CONFIG)
  -v, --verbose       show the output of apt, pip, systemctl and HTTP details
  -d, --debug         also write a shell trace and HTTP headers next to the log
  -y, --yes           do not ask for confirmation
      --curl          send TAXII requests with curl instead of the TAXII client
  -h, --help          this help

Install and set up:
  install [--force]        packages, virtualenv, TLS, server config, systemd
                           service, then account, API root and collection from
                           the config. Rerun it after changing the config.
                           --force reinstalls the OpenTAXII package.
  setup                    only (re)create the account, API root and collection;
                           stores LOCAL_PASSWORD on the server
  collection-add [TITLE] [DESCRIPTION] [--id UUID] [--alias A] [--public] [--public-write]
                           add a local collection (defaults: LOCAL_COLLECTION_*)

Check and inspect:
  check [local|remote|all]        service, TLS, credentials and collection access
  status                          service, versions, collections, object counts
  collections [local|remote|all]  list collections
  config                          effective configuration, secrets hidden
  logs [LINES] [-f]               server journal

Move objects (SRC and DST are local or remote):
  sync [OPTIONS]                  copy remote local
  copy SRC DST [OPTIONS]          read SRC page by page, push each page to DST
  pull SRC [FILE] [OPTIONS]       save SRC as JSON lines, one envelope per page
                                  (FILE omitted or -: standard output)
  push DST FILE [--batch N] [--start N] [--strict]
                                  push a JSON file (envelope, bundle, object
                                  list) or JSON lines, N objects per request
  OPTIONS for sync, copy and pull:
    --limit N            objects per page (default: PAGE_LIMIT, else the server's)
    --added-after TIME   only objects added after TIME (2026-01-31T00:00:00Z)
    --match FIELD=VALUE  TAXII filter, repeatable: --match type=indicator
    --next TOKEN         start at this page (failed runs print the command)
    --max-pages N        stop after N pages
  OPTIONS for sync and copy only:
    --full               read every object, not only those added since the
                         last complete run
    --skip-refused       leave out objects the destination refused in an
                         earlier run (default: SKIP_REFUSED in the config)
    --retry-refused      send them again
    --precheck           ask the destination which objects it already has
                         (manifest) and send only the others; TAXII client only
  sync and copy are incremental: after a run that read every page, they save
  the latest date_added seen (watermark, in STATE_DIR) and the next run asks
  only for objects added after it. One watermark per source collection,
  destination collection and set of --match filters.
  When a server refuses a page because of invalid objects, sync, copy and
  push retry that page object by object, keep the refused objects in a
  -rejected.jsonl file next to the run log, and go on. --strict stops instead.
  When a page gets no answer within HTTP_TIMEOUT, or HTTP 502, 503 or 504
  from a proxy, sync, copy and pull ask for it again after 30 seconds, then 1,
  2, 4 and 8 minutes.

Service and removal:
  start | stop | restart
  backup                   configuration and databases to BACKUP_DIR
  uninstall                remove service and virtualenv; keep config, data, user
  reinstall [--purge] [--force]
                           uninstall + install; --purge starts from scratch
  purge [--no-backup]      remove service, virtualenv, config, TLS, data and
                           user (backup first unless --no-backup)

Support:
  report                   bundle system info, config, service state, journal,
                           a live check and the recent run logs into one file,
                           secrets redacted

TAXII requests go through the TAXII client misp-cabby (TAXII_CLIENT=cabby),
which setup-env.sh installs in venv/ next to the script. When it fails without
an answer from the server, the script repeats the request with curl and shows
what curl sees (TLS or connection error). curl handles the requests itself
with --curl, TAXII_CLIENT=curl, and for http:// URLs, which misp-cabby
refuses.

Each run logs to LOG_DIR (default /var/log/opentaxii-ctl; latest.log is the
last run). On failure the script prints the failed step, line and command.
EOF
}

main() {
    local -a rest=()
    ORIGINAL_ARGS=("$@")
    while (( $# )); do
        case $1 in
            -c | --config)
                (( $# >= 2 )) || usage_error "$1 needs a file"
                CONFIG=$2
                shift ;;
            --config=*) CONFIG=${1#*=} ;;
            -v | --verbose) VERBOSE=1 ;;
            -d | --debug) DEBUG=1 ;;
            -y | --yes) ASSUME_YES=1 ;;
            --curl) FORCE_CURL=1 ;;
            -h | --help) rest=(help) ; break ;;
            --) shift; rest+=("$@"); break ;;
            *) rest+=("$1") ;;
        esac
        shift
    done
    set -- "${rest[@]}"
    COMMAND=${1:-help}
    if (( $# )); then shift; fi
    case $COMMAND in
        help) usage; exit 0 ;;
        version) cmd_version; exit 0 ;;
    esac
    if ! declare -F "cmd_${COMMAND//-/_}" >/dev/null; then
        usage_error "unknown command '$COMMAND'"
    fi
    case $COMMAND in
        install | setup | uninstall | purge | reinstall | start | stop | restart | backup | \
            collection-add | status | report | logs)
            need_root ;;
    esac

    trap on_err ERR
    trap on_exit EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    load_config
    case $COMMAND in
        config | logs) ;;
        *) init_run ;;
    esac
    "cmd_${COMMAND//-/_}" "$@"
}

main "$@"
