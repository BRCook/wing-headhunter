#!/bin/bash
# Install or update Headhunter on this machine, as a service. Run it from a clone of the repository:
#
#   git clone https://github.com/BRCook/wing-headhunter ~/wing-headhunter
#   sudo ~/wing-headhunter/install.sh
#
# It installs the commit the clone has checked out. To update: git -C ~/wing-headhunter pull, then run
# it again. The database and settings are kept.
#
#   sudo ./install.sh             Install, saving every package it needs in /var/cache/headhunter/wheels
#   sudo ./install.sh --offline   Install without internet, from the packages an earlier run saved
#
# It goes offline on its own when it can't reach GitHub. The saved packages only suit a machine of the
# same architecture and Python version, so make them on the machine itself. Set NETAUDIO_WHEEL to a
# wheel's path or URL to install that netaudio instead of the latest release of BRCook/netaudio.
#
# To remove Headhunter: sudo ./uninstall.sh

# Restart under bash if started with sh, which can't run this script.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi

set -euo pipefail

PREFIX=/opt/headhunter
VENV="$PREFIX/venv"
ROOT_HELPER="$PREFIX/root"
WHEELS=/var/cache/headhunter/wheels
SERVICE_USER=headhunter
STATE=/var/lib/headhunter
UNIT_DIR=/usr/local/lib/systemd/system
TMPFILES_DIR=/usr/local/lib/tmpfiles.d
POLKIT_DIR=/etc/polkit-1/rules.d
COMMAND=/usr/local/bin/headhunter
NETAUDIO_RELEASE="https://api.github.com/repos/BRCook/netaudio/releases/latest"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run this with sudo"
offline=false
[[ "${1:-}" == --offline ]] && offline=true

. /etc/os-release
if [[ "${ID:-}" != debian || "${VERSION_ID:-}" != 13 ]]; then
    printf 'Warning: Headhunter is built for Debian 13, and this is %s.\n' "${PRETTY_NAME:-something else}"
fi

PACKAGES=(python3-venv iproute2 openssl curl polkitd git)
missing=()
for package in "${PACKAGES[@]}"; do
    if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q "install ok installed"; then
        missing+=("$package")
    fi
done
if (( ${#missing[@]} )); then
    say "Installing Debian packages: ${missing[*]}"
    apt-get update
    apt-get install -y --no-install-recommends "${missing[@]}"
fi
# The PCI ID database names NICs in the interface lists. Headhunter works without it.
if ! dpkg-query -W -f='${Status}' pci.ids 2>/dev/null | grep -q "install ok installed"; then
    say "Installing the PCI ID database, for NIC names"
    apt-get install -y --no-install-recommends pci.ids || \
        echo "Couldn't install pci.ids. Interfaces are listed without NIC names until it's installed."
fi

# git runs as the clone's owner, which keeps root's files out of the clone
OWNER="$(stat -c %U "$REPO")"
git_() { runuser -u "$OWNER" -- git -C "$REPO" "$@"; }
VERSION="$(git_ describe --tags --always)"
say "Installing Headhunter $VERSION"
if [[ -n "$(git_ status --porcelain --untracked-files=no)" ]]; then
    echo "The clone has changes that aren't committed. Only what's committed is installed."
fi
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
git_ archive HEAD | tar -x -C "$BUILD"

say "Creating the $SERVICE_USER user"
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir "$STATE" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -m 750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE"

install -d -m 755 "$PREFIX" "$WHEELS"
if [[ -x "$VENV/bin/python" && "$("$VENV/bin/python" --version)" != "$(python3 --version)" ]]; then
    echo "Python has changed; making a new environment"
    rm -rf "$VENV"
fi
if [[ ! -x "$VENV/bin/python" ]]; then
    python3 -m venv "$VENV"
fi
python="$VENV/bin/python"

if ! $offline && ! curl -fsS --max-time 10 -o /dev/null https://api.github.com; then
    echo "Can't reach GitHub; installing from the saved packages"
    offline=true
fi
if $offline; then
    ls "$WHEELS"/netaudio-*.whl >/dev/null 2>&1 || die "there are no saved packages yet. Run this once with internet first."
else
    "$python" -m pip install --quiet --upgrade pip
    wheel="${NETAUDIO_WHEEL:-}"
    if [[ -z "$wheel" ]]; then
        say "Finding the latest netaudio release for $(uname -m)"
        release=$(curl -fsSL "$NETAUDIO_RELEASE") || die "could not reach GitHub to find the netaudio release"
        wheel=$(printf '%s' "$release" | "$python" -c '
import json, platform, sys
assets = json.load(sys.stdin)["assets"]
urls = [a["browser_download_url"] for a in assets if a["name"].endswith(".whl") and platform.machine() in a["name"]]
print(urls[0] if urls else "")
')
        [[ -n "$wheel" ]] || die "no netaudio wheel for $(uname -m) in the latest release"
    fi
    say "Saving netaudio and every package Headhunter needs in $WHEELS"
    rm -f "$WHEELS"/netaudio-*.whl
    "$python" -m pip download --quiet --dest "$WHEELS" "$wheel"
    "$python" -m pip download --quiet --dest "$WHEELS" "$BUILD" hatchling
fi

# Installed from the saved packages only, online or not, so an offline install matches
say "Installing into $VENV"
from=(--no-index --find-links "$WHEELS")
wheel=$(ls -t "$WHEELS"/netaudio-*.whl | head -1)
"$python" -m pip install --quiet "${from[@]}" --force-reinstall --no-deps "$wheel"
"$python" -m pip install --quiet "${from[@]}" "$wheel"
"$python" -m pip install --quiet "${from[@]}" --force-reinstall --no-deps "$BUILD"
"$python" -m pip install --quiet "${from[@]}" "$BUILD"

# headhunter-root runs as root, and needs only the standard library and three of Headhunter's modules.
# They're copied to $ROOT_HELPER and run by Debian's Python with -IS: no environment variables, no
# site-packages and no .pth files. Built beside the old copy, then swapped in.
say "Installing headhunter-root in $ROOT_HELPER"
package=$("$python" -c 'import os, headhunter; print(os.path.dirname(headhunter.__file__))')
rm -rf "$ROOT_HELPER.new" "$ROOT_HELPER.old"
install -d -m 755 "$ROOT_HELPER.new/headhunter"
for module in __init__ root network nicnames; do
    install -m 644 "$package/$module.py" "$ROOT_HELPER.new/headhunter/"
done
cat > "$ROOT_HELPER.new/headhunter-root" << 'HELPER'
#!/usr/bin/python3 -IS
"""headhunter-root, run apart from Headhunter's environment: only the standard library and three of its modules."""
import sys

sys.path.insert(0, "/opt/headhunter/root")
from headhunter.root import main  # noqa: E402

main()
HELPER
chmod 755 "$ROOT_HELPER.new/headhunter-root"
/usr/bin/python3 -IS -m compileall -q "$ROOT_HELPER.new/headhunter" >/dev/null || true
chown -R root:root "$ROOT_HELPER.new"
[[ -e "$ROOT_HELPER" ]] && mv "$ROOT_HELPER" "$ROOT_HELPER.old"
mv "$ROOT_HELPER.new" "$ROOT_HELPER"
rm -rf "$ROOT_HELPER.old"

# The headhunter command runs as the service's user, with the service's database
if [[ -e "$COMMAND" ]] && ! grep -q "Installed by Headhunter's install.sh" "$COMMAND"; then
    echo "Leaving $COMMAND alone: it isn't Headhunter's"
else
    cat > "$COMMAND" << COMMAND_SCRIPT
#!/bin/bash
# Installed by Headhunter's install.sh. Runs Headhunter's command line as the $SERVICE_USER user, with the
# service's database. Stop the service first for commands that use netaudio: sudo systemctl stop headhunter
cd /
if [[ "\$(id -un)" == $SERVICE_USER ]]; then
    exec env HOME=$STATE XDG_DATA_HOME=$STATE $VENV/bin/headhunter "\$@"
fi
exec sudo -u $SERVICE_USER env HOME=$STATE XDG_DATA_HOME=$STATE $VENV/bin/headhunter "\$@"
COMMAND_SCRIPT
    chmod 755 "$COMMAND"
fi

say "Installing the systemd units, tmpfiles entry and polkit rule"
install -d "$UNIT_DIR" "$TMPFILES_DIR" "$POLKIT_DIR"
install -m 644 "$REPO"/system/systemd/*.service "$UNIT_DIR/"
install -m 644 "$REPO/system/tmpfiles.d/headhunter.conf" "$TMPFILES_DIR/"
install -m 644 "$REPO/system/polkit/50-headhunter.rules" "$POLKIT_DIR/"
systemd-tmpfiles --create "$TMPFILES_DIR/headhunter.conf"
systemctl daemon-reload

# A first install takes the consoles and settings from a sandbox on this machine, if there is one
DATABASE="$STATE/headhunter/headhunter.db"
SANDBOX="$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)/headhunter-sandbox/data/headhunter"
if [[ ! -e "$DATABASE" && -e "$SANDBOX/headhunter.db" ]]; then
    say "Copying the database from $SANDBOX"
    install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE/headhunter"
    "$python" -I -c 'import sqlite3, sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))' \
        "$SANDBOX/headhunter.db" "$DATABASE"
    [[ -d "$SANDBOX/tls" ]] && cp -r "$SANDBOX/tls" "$STATE/headhunter/"
    chown -R "$SERVICE_USER:$SERVICE_USER" "$STATE/headhunter"
    echo "Stop the sandbox if it's running: two Headhunters would both control the consoles."
fi

say "Starting Headhunter"
systemctl enable headhunter.service >/dev/null 2>&1
systemctl restart headhunter.service

say "Done"
cat << MESSAGE
Headhunter $VERSION is running. Its web page is at http://headhunter.local:8048, unless the name or
port was changed in Setup. On this machine's addresses: $(hostname -I | sed 's/ *$//; s/ /, /g')

  systemctl status headhunter      Whether it's running
  journalctl -u headhunter -f      Its log
  headhunter --help                Its command line, as the $SERVICE_USER user
MESSAGE
