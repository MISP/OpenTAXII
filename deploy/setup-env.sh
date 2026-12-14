#!/bin/sh
# setup-env.sh - set up the one Python environment of OpenTAXII and of the
# deploy scripts, with uv: OpenTAXII from this checkout with the versions of
# its uv.lock, gunicorn for the server, the database driver of the
# configuration, and the TAXII client misp-cabby of opentaxii-ctl.py and
# opentaxii-ctl.sh. venv/ next to this script links to it.
#
# Run it as root from a checkout of the OpenTAXII repository, before the
# scripts and after each git pull ("opentaxii-ctl.py install" runs it too):
#
#   ./setup-env.sh                 python3 (apt-get when missing), uv (from
#                                  PyPI when missing), then the environment
#   ./setup-env.sh --python 3.12   with Python 3.12 (-p; 3.11 to 3.15):
#                                  python3.12 when installed, else uv
#                                  downloads it
#   ./setup-env.sh --force         recreate the environment from scratch
#   ./setup-env.sh --no-client     without misp-cabby (TAXII_CLIENT=curl)
#   ./setup-env.sh --env DIR       the environment in DIR instead of
#                                  INSTALL_DIR/venv (/opt/opentaxii/venv)
#   ./setup-env.sh --config FILE   INSTALL_DIR and the database URLs from FILE
#                                  instead of opentaxii-ctl.conf (-c)
#
# Without --python, an existing environment keeps its Python, and a new one
# gets python3. AUTH_DB_URL and DATA_DB_URL choose the database driver:
# PyMySQL for mysql+pymysql, psycopg2 for postgresql.

set -eu
# The server's user reads the environment.
umask 022

dir=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$dir")
# The uv installed from PyPI when there is none on the PATH.
uv_version=0.13.15
python_request=""
client=yes
force=no
env=""
config=${OPENTAXII_CTL_CONFIG:-$dir/opentaxii-ctl.conf}

usage() {
    sed -n '2,25s/^# \{0,1\}//p' "$0"
}

say() {
    echo "setup-env.sh: $*"
}

fail() {
    for line in "$@"; do
        echo "setup-env.sh: $line" >&2
    done
    exit 1
}

need_value() {
    if [ "$2" -lt 2 ]; then
        echo "setup-env.sh: $1 needs a value" >&2
        exit 2
    fi
}

choose_python() {
    case $1 in
        3.11 | 3.12 | 3.13 | 3.14 | 3.15) python_request=$1 ;;
        *) echo "setup-env.sh: --python $1: use 3.11, 3.12, 3.13, 3.14 or 3.15" >&2; exit 2 ;;
    esac
}

# The value of setting $1 in the configuration file, without quotes or
# comment; empty when the file or the setting is missing.
setting() {
    if [ -f "$config" ]; then
        sed -n "s/^[[:space:]]*$1=//p" "$config" | tail -n 1 |
            sed "s/[[:space:]]#.*\$//; s/^[\"']//; s/[\"'][[:space:]]*\$//"
    fi
}

# apt-get install the Debian packages $@ that are missing (as root).
need_packages() {
    command -v dpkg-query >/dev/null 2>&1 || return 0
    missing=""
    for name in "$@"; do
        if [ "$(dpkg-query -W -f='${Status}' "$name" 2>/dev/null)" != "install ok installed" ]; then
            missing="$missing $name"
        fi
    done
    [ -n "$missing" ] || return 0
    if [ "$(id -u)" != 0 ]; then
        fail "missing:$missing" "run me as root to install it, or run: apt-get install$missing"
    fi
    command -v apt-get >/dev/null 2>&1 || fail "missing:$missing, and apt-get not found: install it by hand"
    say "installing$missing with apt-get"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    # shellcheck disable=SC2086  # one word per package
    apt-get install -y -q --no-install-recommends $missing
}

while [ $# -gt 0 ]; do
    case $1 in
        -p | --python) need_value "$1" $#; choose_python "$2"; shift ;;
        --python=*) choose_python "${1#--python=}" ;;
        --force) force=yes ;;
        --no-client) client=no ;;
        --env) need_value "$1" $#; env=$2; shift ;;
        --env=*) env=${1#--env=} ;;
        -c | --config) need_value "$1" $#; config=$2; shift ;;
        --config=*) config=${1#--config=} ;;
        -h | --help) usage; exit 0 ;;
        *) echo "setup-env.sh: unknown argument $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

if [ ! -f "$root/pyproject.toml" ]; then
    fail "$root/pyproject.toml not found: run $0 from a checkout of the OpenTAXII repository"
fi
if [ ! -f "$root/uv.lock" ]; then
    fail "$root/uv.lock not found: run 'uv lock' in a checkout with access to pypi.org and github.com, and commit uv.lock"
fi

# The environment: --env, else INSTALL_DIR/venv. uv, when installed here, and
# the Pythons uv downloads go next to it.
if [ -z "$env" ]; then
    install_dir=$(setting INSTALL_DIR)
    install_dir=${install_dir:-/opt/opentaxii}
    case $install_dir in
        *'$'* | *'`'* | *'~'*) fail "INSTALL_DIR in $config uses a shell expansion: run $0 --env DIR" ;;
        /*) ;;
        *) fail "INSTALL_DIR in $config is not an absolute path: $install_dir" ;;
    esac
    env=$install_dir/venv
fi
case $env in
    /*) ;;
    *) env=$(pwd)/$env ;;
esac
env=${env%/}
base=$(dirname "$env")
mkdir -p "$base" 2>/dev/null || true
if [ ! -w "$base" ]; then
    fail "cannot write to $base: run me as root, or choose another place with --env DIR"
fi

# The database drivers of the configuration: extras of OpenTAXII.
urls="$(setting AUTH_DB_URL) $(setting DATA_DB_URL)"
extras=""
case $urls in *mysql+pymysql*) extras="$extras --extra pymysql" ;; esac
case $urls in *postgresql*) extras="$extras --extra postgres" ;; esac

old_enough() {
    "$1" -c "import sys; sys.exit(sys.version_info < (3, 11))"
}

if [ "$force" = yes ] && [ -e "$env" ]; then
    say "removing $env (--force)"
    rm -rf -- "$env"
fi

# The Python of the environment, for uv: a path, or a version uv downloads.
if [ -n "$python_request" ]; then
    python=$(command -v "python$python_request" 2>/dev/null || echo "$python_request")
elif "$env/bin/python" -c '' >/dev/null 2>&1; then
    python=$("$env/bin/python" -c 'import sys; print(sys._base_executable)')
else
    need_packages python3
    python=$(command -v python3 2>/dev/null) || fail "python3 not found: install Python 3.11 or later"
fi
case $python in
    /*)
        if ! old_enough "$python"; then
            version=$("$python" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
            fail "$python is Python $version: OpenTAXII needs 3.11 or later" \
                "run $0 --python 3.12 (uv downloads it when it is not installed)"
        fi
        ;;
esac

# uv: the one on the PATH, else the one installed here from PyPI.
uv=$(command -v uv 2>/dev/null || true)
if [ -z "$uv" ]; then
    tools=$base/uv
    uv=$tools/bin/uv
    case $("$uv" --version 2>/dev/null || true) in
        "uv $uv_version" | "uv $uv_version "*) installed=yes ;;
        *) installed=no ;;
    esac
    if [ "$installed" = no ]; then
        need_packages python3 python3-venv
        say "installing uv $uv_version from PyPI in $tools"
        rm -rf -- "$tools"
        python3 -m venv "$tools" ||
            fail "cannot create $tools" "on Debian and Ubuntu, python3-venv provides the venv module"
        "$tools/bin/python" -m pip install --disable-pip-version-check -q "uv==$uv_version" ||
            fail "cannot install uv from PyPI" "pip says why above; no access to pypi.org? Set https_proxy or PIP_INDEX_URL"
    fi
fi

# OpenTAXII from the checkout, with the locked versions, uv.lock left as it
# is. Not editable: a git pull does not change the server until this runs
# again, and then OpenTAXII is always rebuilt (uv would reuse its last build
# when only the code changed). Copies, not links to uv's cache, which belongs
# to whoever runs this.
groups="--group deploy"
what="OpenTAXII, gunicorn"
if [ "$client" = yes ]; then
    groups="$groups --group taxii-client"
    what="$what, misp-cabby"
fi
case $extras in *pymysql*) what="$what, PyMySQL" ;; esac
case $extras in *postgres*) what="$what, psycopg2" ;; esac
say "uv sync $what in $env (Python $python, versions of $root/uv.lock)"
# shellcheck disable=SC2086  # one word per option
if ! (cd "$root" && UV_PROJECT_ENVIRONMENT=$env UV_PYTHON_INSTALL_DIR=$base/python UV_LINK_MODE=copy \
    "$uv" sync --locked --no-editable --reinstall-package misp-opentaxii --compile-bytecode \
    --no-default-groups $groups $extras --python "$python"); then
    fail "cannot set up $env" \
        "uv says why above; uv.lock out of date? Run 'uv lock' in a checkout and commit it" \
        "no access to pypi.org or github.com? Set https_proxy"
fi

# The scripts find the environment in venv/ next to them.
link=$dir/venv
if [ "$env" != "$link" ]; then
    if [ -d "$link" ] && [ ! -L "$link" ]; then
        say "removing the environment $link: the scripts use $env from now on"
        rm -rf -- "$link"
    fi
    ln -sfn "$env" "$link"
fi

versions=$("$env/bin/python" -c '
import sys
from importlib.metadata import PackageNotFoundError, version
def v(name):
    try:
        return f"{name} {version(name)}"
    except PackageNotFoundError:
        return f"no {name}"
print("Python %d.%d.%d" % sys.version_info[:3], *map(v, ("misp-opentaxii", "stix2", "gunicorn", "misp-cabby")), sep=", ")
')
say "$env ready: $versions"
if [ "$env" != "$link" ]; then
    say "$link links to it"
fi
if [ "$client" = no ]; then
    say "no TAXII client (--no-client): set TAXII_CLIENT=curl in opentaxii-ctl.conf"
fi
