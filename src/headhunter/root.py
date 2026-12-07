"""headhunter-root: the one job Headhunter needs root for.

    headhunter-root dante-route <dante interface> <management interface>
    headhunter-root dante-route-restore
    headhunter-root request

dante-route keeps the Dante interface from becoming a default route:

- It adds a marked block to /etc/dhcpcd.conf with `nogateway` for the Dante interface, so
  DHCP stops giving it a default route.
- It removes a default route through the Dante interface straight away, as long as another
  interface has one of its own.

dante-route-restore removes Headhunter's block from /etc/dhcpcd.conf. DHCP gives the Dante
interface its default route back the next time it renews the lease.

request does one of those jobs as Headhunter's service asked, in /run/headhunter/root-request.json,
and writes what happened to /run/headhunter-root/result.json. The service starts it through
headhunter-root.service, which polkit lets the headhunter user start. Run by hand, Headhunter
uses `sudo -n` instead.

It checks both names strictly, writes dhcpcd.conf atomically, and keeps a backup of the file as
it was before Headhunter first changed it.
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
REQUEST = Path("/run/headhunter/root-request.json")  # Written by the service, as the headhunter user
RESULT = Path("/run/headhunter-root/result.json")  # Written here, as root; the service reads it
MAX_REQUEST_BYTES = 4096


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


def write_atomically(path: Path, text: str, backup: bool = True) -> None:
    """Replace a file in one step. With backup, the file as it first was is kept beside it."""
    saved = path.with_name(path.name + ".headhunter-backup")
    if backup and path.exists() and not saved.exists():
        shutil.copy2(path, saved)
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


def read_request(path: Path = REQUEST) -> dict:
    """The service's request. A link in its place is refused: the folder belongs to the service."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
        data = file.read(MAX_REQUEST_BYTES + 1)
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("The request is too long")
    request = json.loads(data)
    if not isinstance(request, dict):
        raise ValueError("The request isn't a JSON object")
    return request


def do_request(request: dict, conf: Path = DHCPCD_CONF, run=subprocess.run) -> list[str]:
    job = request.get("job")
    if job == "dante-route":
        dante, mgmt = request.get("dante"), request.get("mgmt")
        if not (isinstance(dante, str) and isinstance(mgmt, str)):
            raise ValueError("The request needs the Dante and management interfaces")
        return dante_route(dante, mgmt, conf, run)
    if job == "dante-route-restore":
        return restore(conf)
    raise ValueError(f"Unknown job {job!r}")


def answer_request(request_path: Path = REQUEST, result_path: Path = RESULT, conf: Path = DHCPCD_CONF,
                   run=subprocess.run) -> dict:
    """Do the service's request, and write the result where the service reads it.

    The result carries the request's ID, which tells the service the result is for its request.
    """
    result_path.unlink(missing_ok=True)
    request_id = None
    try:
        request = read_request(request_path)
        if isinstance(request.get("id"), str) and len(request["id"]) <= 64:
            request_id = request["id"]
        result = {"ok": True, "lines": do_request(request, conf, run) or ["Nothing to change"]}
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        result = {"ok": False, "lines": [str(error)]}
    result["id"] = request_id
    write_atomically(result_path, json.dumps(result) + "\n", backup=False)
    return result


USAGE = ("Usage: headhunter-root dante-route <dante interface> <management interface>\n"
         "       headhunter-root dante-route-restore\n"
         "       headhunter-root request")


def main() -> None:
    arguments = sys.argv[1:]
    if not ((len(arguments) == 3 and arguments[0] == "dante-route")
            or arguments in (["dante-route-restore"], ["request"])):
        raise SystemExit(USAGE)
    if os.geteuid() != 0:
        raise SystemExit("headhunter-root must run as root")
    if arguments == ["request"]:
        result = answer_request()
        print("\n".join(result["lines"]))
        raise SystemExit(0 if result["ok"] else 1)
    try:
        done = restore() if arguments[0] == "dante-route-restore" else dante_route(arguments[1], arguments[2])
        for line in done or ["Nothing to change"]:
            print(line)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"headhunter-root: {error}") from None


if __name__ == "__main__":
    main()
