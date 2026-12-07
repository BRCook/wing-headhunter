"""The machine's network interfaces, and which ones Headhunter uses for what.

Headhunter keeps its traffic apart:

- **Management interface:** finding and controlling consoles, and the web page.
- **Dante interface:** finding Dante cards, and netaudio. Nothing else goes here, and the web
  page is never served on it.
- **Web interfaces:** where the web page and its headhunter.local advertisement are offered.
  The management interface always is; the Dante interface never is.

Any interface the system has can be chosen, VLAN interfaces included: a trunk port carrying
VLAN 10 for Dante and VLAN 20 for management shows up as two interfaces. Headhunter sets up
nothing itself. Until both interfaces are chosen, it uses every interface, as before.
"""

import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from headhunter.nicnames import nic_name

log = logging.getLogger(__name__)

INTERFACE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,14}")
SYSFS = Path("/sys/class/net")


@dataclass(frozen=True)
class Interface:
    name: str
    up: bool
    addresses: tuple[tuple[str, int], ...]  # (IPv4 address, prefix length)
    vlan_of: str | None = None  # The interface a VLAN interface runs on
    vlan_id: int | None = None
    default_route: bool = False  # A default route goes out through it
    loopback: bool = False
    physical: bool = False  # It runs on a NIC: a NIC itself, or a VLAN on one
    nic: str | None = None  # The NIC's name, such as "Intel I226-V"
    driver: str | None = None  # The NIC's driver, such as "igc"

    @property
    def ips(self) -> list[str]:
        return [address for address, _ in self.addresses if not ipaddress.ip_address(address).is_link_local] or \
            [address for address, _ in self.addresses]

    @property
    def broadcasts(self) -> list[str]:
        return [str(ipaddress.ip_network(f"{address}/{prefix}", strict=False).broadcast_address)
                for address, prefix in self.addresses if prefix < 31]

    def describe(self) -> dict:
        return {"name": self.name, "up": self.up, "addresses": [f"{a}/{p}" for a, p in self.addresses],
                "vlan_of": self.vlan_of, "vlan_id": self.vlan_id, "default_route": self.default_route,
                "physical": self.physical, "nic": self.nic, "driver": self.driver}


def _ip(*args: str) -> object:
    command = shutil.which("ip") or "/usr/sbin/ip"
    result = subprocess.run([command, "-j", *args], capture_output=True, text=True, timeout=5)
    return json.loads(result.stdout or "[]")


def _vlan_parent(name: str, sysfs: Path) -> str | None:
    """The interface a VLAN interface runs on, from its lower_<parent> link. None if it isn't a VLAN."""
    try:
        if "DEVTYPE=vlan" not in (sysfs / name / "uevent").read_text().split():
            return None
        lower = [entry.name for entry in (sysfs / name).iterdir() if entry.name.startswith("lower_")]
    except OSError:
        return None
    return lower[0].removeprefix("lower_") if len(lower) == 1 else None


def nic_of(name: str, sysfs: Path | None = None) -> str | None:
    """The NIC an interface runs on: itself, or for a VLAN the NIC under it. None if it has no NIC."""
    sysfs = sysfs or SYSFS
    for _ in range(8):  # A VLAN on a VLAN is followed down
        if (sysfs / name / "device").exists():
            return name
        parent = _vlan_parent(name, sysfs)
        if parent is None:
            return None
        name = parent
    return None


def _hardware(name: str, sysfs: Path | None = None) -> dict:
    """What an interface runs on: whether it has a NIC, and the NIC's name and driver."""
    sysfs = sysfs or SYSFS
    nic = nic_of(name, sysfs)
    if nic is None:
        return {"physical": False}
    link = sysfs / nic / "device" / "driver"
    return {"physical": True, "nic": nic_name(nic, sysfs),
            "driver": os.path.basename(os.readlink(link)) if link.is_symlink() else None}


def read_interfaces() -> list[Interface]:
    """Every interface the system has, from `ip`. Empty if `ip` isn't available."""
    try:
        links = _ip("-d", "addr", "show")
        routes = _ip("-4", "route", "show", "default")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    defaults = {route.get("dev") for route in routes if isinstance(route, dict)}
    found = []
    for link in links if isinstance(links, list) else []:
        info = link.get("linkinfo") or {}
        vlan = info.get("info_kind") == "vlan"
        found.append(Interface(
            name=link.get("ifname", ""),
            up="UP" in (link.get("flags") or []) and link.get("operstate") != "DOWN",
            addresses=tuple((a["local"], int(a.get("prefixlen", 32))) for a in link.get("addr_info") or []
                            if a.get("family") == "inet" and "local" in a),
            vlan_of=link.get("link") if vlan else None,
            vlan_id=(info.get("info_data") or {}).get("id") if vlan else None,
            default_route=link.get("ifname") in defaults,
            loopback="LOOPBACK" in (link.get("flags") or []),
            **_hardware(link.get("ifname", "")),
        ))
    return found


@dataclass
class Plan:
    """Which interfaces Headhunter uses for what. Empty names mean not chosen yet."""

    dante: str = ""
    mgmt: str = ""
    web: str | list[str] = "all"  # "all" (every interface but the Dante one) or a list of names
    interfaces: list[Interface] = field(default_factory=list)  # As last read

    @property
    def chosen(self) -> bool:
        """Both interfaces are chosen, and differ. Only then is traffic kept apart."""
        return bool(self.dante and self.mgmt and self.dante != self.mgmt)

    def get(self, name: str) -> Interface | None:
        return next((i for i in self.interfaces if i.name == name), None)

    def interface_of(self, address: str) -> str | None:
        return next((i.name for i in self.interfaces if any(a == address for a, _ in i.addresses)), None)

    def mgmt_ip(self) -> str | None:
        """The address to talk to consoles from, once interfaces are chosen."""
        if not self.chosen:
            return None
        interface = self.get(self.mgmt)
        return interface.ips[0] if interface and interface.ips else None

    def dante_ip(self) -> str | None:
        if not self.chosen:
            return None
        interface = self.get(self.dante)
        return interface.ips[0] if interface and interface.ips else None

    def console_broadcasts(self) -> list[str] | None:
        """Where to broadcast for consoles: the management interface's networks, or None for everywhere."""
        if not self.chosen:
            return None
        interface = self.get(self.mgmt)
        return interface.broadcasts if interface else []

    def web_allowed(self, name: str | None) -> bool:
        """Whether the web page is offered on an interface."""
        if not self.chosen:
            return True
        if name is None:
            return False
        interface = self.get(name)
        if interface is not None and interface.loopback:
            return True
        if name == self.dante:
            return False
        if name == self.mgmt:
            return True
        return self.web == "all" or name in self.web

    def web_addresses(self) -> list[str] | None:
        """The addresses to serve the web page on, or None for every address."""
        if not self.chosen:
            return None
        return [ip for i in self.interfaces if self.web_allowed(i.name) for ip, _ in i.addresses]

    def dante_has_default_route(self) -> bool:
        interface = self.get(self.dante) if self.chosen else None
        return bool(interface and interface.default_route)


plan = Plan()  # Shared by everything that sends traffic


def configure(dante: str, mgmt: str, web: str | list[str]) -> None:
    plan.dante, plan.mgmt, plan.web = dante, mgmt, web
    refresh()


def refresh() -> bool:
    """Read the interfaces again. Returns whether anything changed."""
    interfaces = read_interfaces()
    changed = interfaces != plan.interfaces
    plan.interfaces = interfaces
    return changed


def parse_interface(text: str) -> str:
    name = text.strip()
    if name and not INTERFACE_NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not an interface name")
    return name


def parse_web_interfaces(text: str) -> str | list[str]:
    value = text.strip()
    if value in ("", "all"):
        return "all"
    names = [parse_interface(part) for part in value.split(",") if part.strip()]
    return names or "all"
