#!/bin/sh
# setup-env.sh - set up the Python environment of opentaxii-ctl.py and
# opentaxii-ctl.sh: a virtualenv in venv/ next to this script, with the TAXII
# client misp-cabby. Both scripts run their Python code with it.
#
# Run it before either script, and again after a Python upgrade:
#
#   ./setup-env.sh                 python3 and python3-venv (apt-get, as root,
#                                  when missing), venv/, misp-cabby
#   ./setup-env.sh --force         recreate venv/ from scratch
#   ./setup-env.sh --no-client     venv/ without misp-cabby (TAXII_CLIENT=curl)
#   ./setup-env.sh --package SPEC  another misp-cabby: pip version, file or URL
#
# Without root, python3 and python3-venv must already be installed.

set -eu

dir=$(cd "$(dirname "$0")" && pwd)
env=$dir/venv
package="misp-cabby==1.0.0"
client=yes
force=no

usage() {
    sed -n '2,14s/^# \{0,1\}//p' "$0"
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

while [ $# -gt 0 ]; do
    case $1 in
        --force) force=yes ;;
        --no-client) client=no ;;
        --package)
            if [ $# -lt 2 ]; then
                echo "setup-env.sh: --package needs a value" >&2
                exit 2
            fi
            package=$2
            shift
            ;;
        --package=*) package=${1#--package=} ;;
        -h | --help) usage; exit 0 ;;
        *) echo "setup-env.sh: unknown argument $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

# python3 and its venv module: python3-venv on Debian and Ubuntu.
missing=""
if command -v dpkg-query >/dev/null 2>&1; then
    for name in python3 python3-venv; do
        if [ "$(dpkg-query -W -f='${Status}' "$name" 2>/dev/null)" != "install ok installed" ]; then
            missing="$missing $name"
        fi
    done
elif ! command -v python3 >/dev/null 2>&1; then
    fail "python3 not found: install Python 3.10 or later, with its venv module"
fi
if [ -n "$missing" ]; then
    if [ "$(id -u)" != 0 ]; then
        fail "missing:$missing" "run me as root to install it, or run: apt-get install$missing"
    fi
    command -v apt-get >/dev/null 2>&1 || fail "missing:$missing, and apt-get not found: install it by hand"
    say "installing$missing with apt-get"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    # shellcheck disable=SC2086  # one word per package
    apt-get install -y -q --no-install-recommends $missing
fi

version=$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
    fail "opentaxii-ctl needs Python 3.10 or later; python3 is $version (Debian 12, Ubuntu 22.04 or later have it)"

# Recreate the virtualenv when asked, when it is broken, or when it was made
# with another Python version: its packages belong to that version.
if [ -e "$env" ]; then
    made_with=$(sed -n 's/^version *= *//p' "$env/pyvenv.cfg" 2>/dev/null || true)
    reason=""
    if [ "$force" = yes ]; then
        reason="--force"
    elif ! "$env/bin/python" -c '' >/dev/null 2>&1; then
        reason="it is broken"
    elif [ "${made_with%.*}" != "${version%.*}" ]; then
        reason="it uses Python ${made_with:-unknown}, python3 is $version"
    fi
    if [ -n "$reason" ]; then
        say "recreating $env: $reason"
        rm -rf -- "$env"
    fi
fi
if [ ! -e "$env" ]; then
    say "creating $env (Python $version)"
    if ! python3 -m venv "$env"; then
        rm -rf -- "$env"
        fail "cannot create $env" "on Debian and Ubuntu, python3-venv provides the venv module: apt-get install python3-venv"
    fi
fi

python=$env/bin/python
say "upgrading pip"
"$python" -m pip install --disable-pip-version-check -q -U pip

if [ "$client" = no ]; then
    say "$env ready: Python $version, no TAXII client (--no-client): set TAXII_CLIENT=curl in opentaxii-ctl.conf"
    exit 0
fi
say "pip install $package"
if ! "$python" -m pip install --disable-pip-version-check -q "$package"; then
    case ${version%.*} in
        3.11 | 3.12) why="pip says why above; no access to pypi.org? Set https_proxy or PIP_INDEX_URL" ;;
        *) why="misp-cabby 1.0.0 needs Python 3.11 or 3.12; python3 is $version" ;;
    esac
    fail "cannot install $package" "$why" \
        "to work without it: $0 --no-client, then set TAXII_CLIENT=curl in opentaxii-ctl.conf"
fi
cabby=$("$python" -c 'from importlib.metadata import version; print(version("misp-cabby"))')
say "$env ready: Python $version, misp-cabby $cabby"
