"""Following Virgil's network choices, for a machine that runs both.

Virgil publishes its network choices in /run/dante-virgil-public/network.json, readable by
anyone:

    {"version": 1, "ptp_interface": "eth0.10", "mgmt_interface": "eth0.20", "web_interfaces": "all",
     "manages_lease_names": true, "manages_gateway": true, "offers_interface_setup": true}

It rewrites the file whenever one of these changes, and removes it when it stops cleanly. A
crash or power cut can leave an old copy behind, so the file only counts while
dante-virgil.service is active.

Virgil's PTP interface faces the Dante devices, so it is Headhunter's Dante interface.
"""

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from headhunter import network

NETWORK_FILE = Path("/run/dante-virgil-public/network.json")
SERVICE = "dante-virgil.service"
VERSION = 1


@dataclass(frozen=True)
class VirgilNetwork:
    dante: str
    mgmt: str
    web: str | list[str]
    manages_lease_names: bool
    manages_gateway: bool
    offers_interface_setup: bool


class NotAvailable(Exception):
    """Why Virgil's choices can't be followed right now."""


def service_active() -> bool:
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return False
    try:
        return subprocess.run([systemctl, "is-active", "--quiet", SERVICE], timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def parse(data: object) -> VirgilNetwork:
    """Virgil's choices from the file's contents. Raises NotAvailable for anything unexpected."""
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise NotAvailable("Virgil's network file is in a format Headhunter doesn't know")
    try:
        dante = network.parse_interface(str(data.get("ptp_interface") or ""))
        mgmt = network.parse_interface(str(data.get("mgmt_interface") or ""))
        web = data.get("web_interfaces", "all")
        web = "all" if web == "all" else [network.parse_interface(str(name)) for name in web]
    except (ValueError, TypeError) as error:
        raise NotAvailable(f"Virgil's network file has an interface Headhunter can't use: {error}") from error
    if not dante or not mgmt:
        raise NotAvailable("Virgil hasn't chosen its interfaces yet")
    return VirgilNetwork(dante, mgmt, web, bool(data.get("manages_lease_names")), bool(data.get("manages_gateway")),
                         bool(data.get("offers_interface_setup")))


def read(path: Path = NETWORK_FILE, active=service_active) -> VirgilNetwork:
    """Virgil's current network choices. Raises NotAvailable, saying why, when they can't be trusted."""
    if not active():
        raise NotAvailable("Virgil isn't running")
    try:
        return parse(json.loads(path.read_text()))
    except FileNotFoundError as error:
        raise NotAvailable("Virgil isn't publishing its network choices") from error
    except (OSError, ValueError) as error:
        raise NotAvailable(f"Virgil's network file can't be read: {error}") from error
