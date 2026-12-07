"""headhunter-root: the one job Headhunter needs root for.

    headhunter-root dante-route <dante interface> <management interface>
    headhunter-root dante-route-restore

dante-route keeps the Dante interface from becoming a default route:

- It adds a marked block to /etc/dhcpcd.conf with `nogateway` for the Dante interface, so
  DHCP stops giving it a default route.
- It removes a default route through the Dante interface straight away, as long as another
  interface has one of its own.

dante-route-restore removes Headhunter's block from /etc/dhcpcd.conf. DHCP gives the Dante
interface its default route back the next time it renews the lease.

It checks both names strictly, writes dhcpcd.conf atomically, and keeps a backup of the file as
it was before Headhunter first changed it. Headhunter runs it with `sudo -n`; the Debian
package will allow it through polkit.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from headhunter.network import INTERFACE_NAME

DHCPCD_CONF = Path("/etc/dhcpcd.conf")
BLOCK_START = "# Begin: set by Headhunter"
BLOCK_END = "# End: set by Headhunter"
IP_COMMANDS = ("/usr/sbin/ip", "/sbin/ip", "/usr/bin/ip", "/bin/ip")


def apply_dhcpcd(text: str, dante: str | None, mgmt: str | None) -> str:
    """dhcpcd.conf with Headhunter's block for the Dante interface, replacing any earlier one.

    The block sits between two marker comments at the end of the file, where it can be replaced
    or removed without touching anything else.
    """
    lines = text.splitlines()
    if BLOCK_START in lines and BLOCK_END in lines[lines.index(BLOCK_START):]:
        start = lines.index(BLOCK_START)
        end = lines.index(BLOCK_END, start)
        lines = lines[:start] + lines[end + 1:]
        while lines and not lines[-1].strip():
            lines.pop()
    if dante and dante != mgmt:
        if lines:
            lines.append("")
        lines += [BLOCK_START,
                  "# The Dante interface must not become the default route.",
                  f"interface {dante}",
                  "nogateway",
                  BLOCK_END]
    return "\n".join(lines) + ("\n" if lines else "")


def has_block(conf: Path = DHCPCD_CONF) -> bool:
    """Whether Headhunter's block is in dhcpcd.conf. The file is readable without root."""
    try:
        return BLOCK_START in conf.read_text()
    except OSError:
        return False


def ip_command() -> str:
    return next((path for path in IP_COMMANDS if os.path.exists(path)), "ip")


def drop_default_route(dante: str, run=subprocess.run) -> str | None:
    """Remove a default route through the Dante interface, if another interface has one.
    Returns what was done, or None."""
    result = run([ip_command(), "-j", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=5)
    try:
        routes = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    through_dante = [r for r in routes if r.get("dev") == dante]
    elsewhere = [r for r in routes if r.get("dev") != dante]
    if not through_dante:
        return None
    if not elsewhere:
        return f"Kept the default route through {dante}: no other interface has one"
    run([ip_command(), "-4", "route", "del", "default", "dev", dante], timeout=5, check=True)
    return f"Removed the default route through {dante}; {elsewhere[0].get('dev')} still has one"


def write_atomically(path: Path, text: str) -> None:
    backup = path.with_name(path.name + ".headhunter-backup")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w") as file:
            file.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def dante_route(dante: str, mgmt: str, conf: Path = DHCPCD_CONF, run=subprocess.run) -> list[str]:
    """Keep the Dante interface from being a default route. Returns what was done."""
    for name in (dante, mgmt):
        if not INTERFACE_NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not an interface name")
    if dante == mgmt:
        raise ValueError("The Dante and management interfaces must differ")
    done = []
    if conf.exists():
        old = conf.read_text()
        new = apply_dhcpcd(old, dante, mgmt)
        if new != old:
            write_atomically(conf, new)
            done.append(f"Updated {conf}: DHCP won't give {dante} a default route")
    else:
        done.append(f"There is no {conf}, so DHCP may give {dante} a default route again")
    dropped = drop_default_route(dante, run)
    if dropped:
        done.append(dropped)
    return done


def restore(conf: Path = DHCPCD_CONF) -> list[str]:
    """Remove Headhunter's block from dhcpcd.conf. Returns what was done."""
    if not conf.exists():
        return []
    old = conf.read_text()
    new = apply_dhcpcd(old, None, None)
    if new == old:
        return []
    write_atomically(conf, new)
    return [f"Updated {conf}: DHCP may give the Dante interface a default route again when it renews"]


USAGE = ("Usage: headhunter-root dante-route <dante interface> <management interface>\n"
         "       headhunter-root dante-route-restore")


def main() -> None:
    arguments = sys.argv[1:]
    if not ((len(arguments) == 3 and arguments[0] == "dante-route")
            or arguments == ["dante-route-restore"]):
        raise SystemExit(USAGE)
    if os.geteuid() != 0:
        raise SystemExit("headhunter-root must run as root")
    try:
        done = restore() if arguments[0] == "dante-route-restore" else dante_route(arguments[1], arguments[2])
        for line in done or ["Nothing to change"]:
            print(line)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"headhunter-root: {error}") from None


if __name__ == "__main__":
    main()
