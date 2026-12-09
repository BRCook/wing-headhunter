#!/bin/bash
# Remove Headhunter from this machine.
#
#   sudo ./uninstall.sh           Keeps the database and settings (/var/lib/headhunter) and the saved
#                                 packages (/var/cache/headhunter)
#   sudo ./uninstall.sh --purge   Removes those too, and the headhunter user
#
# The Debian packages install.sh installed are left alone.

# Restart under bash if started with sh, which can't run this script.
if [ -z "${BASH_VERSION:-}" ]; then exec bash "$0" "$@"; fi

set -euo pipefail

PREFIX=/opt/headhunter
SERVICE_USER=headhunter
UNIT_DIR=/usr/local/lib/systemd/system
TMPFILES_DIR=/usr/local/lib/tmpfiles.d
POLKIT_DIR=/etc/polkit-1/rules.d
COMMAND=/usr/local/bin/headhunter

[[ $EUID -eq 0 ]] || { echo "uninstall.sh: run this with sudo" >&2; exit 1; }
if dpkg-query -W -f='${Status}' wing-headhunter 2>/dev/null | grep -q "install ok installed"; then
    echo "uninstall.sh: Headhunter is installed from its package. Remove that instead: sudo apt remove wing-headhunter" >&2
    exit 1
fi
purge=false
[[ "${1:-}" == --purge ]] && purge=true

echo "Stopping Headhunter"
systemctl disable --now headhunter.service 2>/dev/null || true
systemctl stop headhunter-root.service 2>/dev/null || true

if [[ -e /etc/dhcpcd.conf ]] && grep -q '^# Begin: set by Headhunter$' /etc/dhcpcd.conf; then
    echo "Removing Headhunter's lines from dhcpcd.conf. The Dante interface may get a default route again when its lease renews."
    if [[ -x "$PREFIX/root/headhunter-root" ]]; then
        "$PREFIX/root/headhunter-root" dante-route-restore >/dev/null
    else
        sed -i '/^# Begin: set by Headhunter$/,/^# End: set by Headhunter$/d' /etc/dhcpcd.conf
    fi
fi

echo "Removing Headhunter's files"
if [[ -e "$COMMAND" ]] && grep -q "Installed by Headhunter's install.sh" "$COMMAND"; then
    rm -f "$COMMAND"
fi
rm -f "$UNIT_DIR/headhunter.service" "$UNIT_DIR/headhunter-root.service" \
    "$TMPFILES_DIR/headhunter.conf" "$POLKIT_DIR/50-headhunter.rules"
rm -rf "$PREFIX" /run/headhunter /run/headhunter-root /run/headhunter-public
systemctl daemon-reload

if $purge; then
    echo "Removing the database and settings, the saved packages, and the $SERVICE_USER user"
    rm -rf /var/lib/headhunter /var/cache/headhunter
    rm -f /etc/dhcpcd.conf.headhunter-backup
    userdel "$SERVICE_USER" 2>/dev/null || true
else
    echo "The database and settings are still in /var/lib/headhunter, and the saved packages in"
    echo "/var/cache/headhunter. To remove them too: sudo $0 --purge"
fi
