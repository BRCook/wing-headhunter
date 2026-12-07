"""Choosing interfaces, keeping traffic on them, and keeping the Dante interface off the default route."""

import asyncio
import json
import subprocess

import pytest

from headhunter import network, nicnames, root

# `ip -j -d addr show` on a machine with a trunk port: VLAN 10 for Dante, VLAN 20 for management
LINKS = [
    {"ifname": "lo", "flags": ["LOOPBACK", "UP"], "operstate": "UNKNOWN",
     "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]},
    {"ifname": "eth0", "flags": ["BROADCAST", "UP"], "operstate": "UP", "addr_info": []},
    {"ifname": "eth0.10", "link": "eth0", "flags": ["BROADCAST", "UP"], "operstate": "UP",
     "linkinfo": {"info_kind": "vlan", "info_data": {"protocol": "802.1Q", "id": 10}},
     "addr_info": [{"family": "inet", "local": "192.168.20.5", "prefixlen": 24}]},
    {"ifname": "eth0.20", "link": "eth0", "flags": ["BROADCAST", "UP"], "operstate": "UP",
     "linkinfo": {"info_kind": "vlan", "info_data": {"protocol": "802.1Q", "id": 20}},
     "addr_info": [{"family": "inet", "local": "192.168.30.15", "prefixlen": 24}]},
    {"ifname": "wlan0", "flags": ["BROADCAST", "UP"], "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.10.100.7", "prefixlen": 24}]},
]
ROUTES = [{"dst": "default", "gateway": "192.168.30.1", "dev": "eth0.20"},
          {"dst": "default", "gateway": "192.168.20.1", "dev": "eth0.10"}]


def _sysfs(root):
    """/sys/class/net for the machine above: eth0 and wlan0 are NICs; eth0.10 and eth0.20 are VLANs on eth0."""
    for name, vendor, device, driver in (("eth0", "8086", "125c", "igc"), ("wlan0", "8086", "2725", "iwlwifi")):
        folder = root / name / "device"
        folder.mkdir(parents=True)
        (folder / "vendor").write_text(f"0x{vendor}\n")
        (folder / "device").write_text(f"0x{device}\n")
        (root / "drivers" / driver).mkdir(parents=True)
        (folder / "driver").symlink_to(root / "drivers" / driver)
    for name in ("eth0.10", "eth0.20"):
        (root / name).mkdir()
        (root / name / "uevent").write_text(f"DEVTYPE=vlan\nINTERFACE={name}\n")
        (root / name / "lower_eth0").symlink_to(root / "eth0")
    (root / "lo").mkdir()
    return root


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A machine with the interfaces above. The shared plan is put back afterwards."""
    def ip(*args):
        return ROUTES if "route" in args else LINKS

    monkeypatch.setattr(network, "_ip", ip)
    monkeypatch.setattr(network, "SYSFS", _sysfs(tmp_path / "net"))
    monkeypatch.setattr(nicnames, "database", lambda: nicnames.parse(
        "8086  Intel Corporation\n\t125c  Ethernet Controller I226-V\n\t2725  Wi-Fi 6E AX210/AX1675* 2x2 [Typhoon Peak]\n"))
    saved = (network.plan.dante, network.plan.mgmt, network.plan.web, network.plan.interfaces)
    yield
    network.plan.dante, network.plan.mgmt, network.plan.web, network.plan.interfaces = saved


def test_vlan_interfaces_are_listed_as_interfaces(machine):
    found = {i.name: i for i in network.read_interfaces()}
    assert found["eth0.10"].vlan_of == "eth0" and found["eth0.10"].vlan_id == 10
    assert found["eth0.20"].addresses == (("192.168.30.15", 24),)
    assert found["eth0.10"].default_route and found["eth0.20"].default_route and not found["wlan0"].default_route
    assert found["lo"].loopback
    assert found["eth0.10"].describe()["addresses"] == ["192.168.20.5/24"]


def test_a_vlan_is_labelled_with_the_nic_under_it(machine):
    found = {i.name: i for i in network.read_interfaces()}
    assert (found["eth0"].nic, found["eth0"].driver) == ("Intel I226-V", "igc")
    assert (found["eth0.10"].physical, found["eth0.10"].nic, found["eth0.10"].driver) == (True, "Intel I226-V", "igc")
    assert found["wlan0"].driver == "iwlwifi"
    assert not found["lo"].physical


def test_a_vlan_on_a_vlan_is_followed_down_to_the_nic(machine):
    stacked = network.SYSFS / "eth0.10.5"
    stacked.mkdir()
    (stacked / "uevent").write_text("DEVTYPE=vlan\n")
    (stacked / "lower_eth0.10").symlink_to(network.SYSFS / "eth0.10")
    assert network.nic_of("eth0.10.5") == "eth0"
    assert network.nic_of("lo") is None


def test_until_both_are_chosen_every_interface_is_used(machine):
    network.configure("eth0.10", "", "all")
    assert not network.plan.chosen
    assert network.plan.web_addresses() is None and network.plan.console_broadcasts() is None
    assert network.plan.mgmt_ip() is None and network.plan.web_allowed("eth0.10")


def test_traffic_is_kept_on_its_interface(machine):
    network.configure("eth0.10", "eth0.20", "all")
    plan = network.plan
    assert plan.chosen
    assert plan.mgmt_ip() == "192.168.30.15" and plan.dante_ip() == "192.168.20.5"
    assert plan.console_broadcasts() == ["192.168.30.255"]  # Only the management network
    assert not plan.web_allowed("eth0.10")  # Never on Dante
    assert plan.web_allowed("eth0.20") and plan.web_allowed("wlan0") and plan.web_allowed("lo")
    assert "192.168.20.5" not in plan.web_addresses()
    assert plan.dante_has_default_route()


def test_the_page_can_be_limited_to_some_interfaces(machine):
    network.configure("eth0.10", "eth0.20", ["eth0.10"])  # Asking for Dante changes nothing
    assert sorted(network.plan.web_addresses()) == ["127.0.0.1", "192.168.30.15"]
    network.configure("eth0.10", "eth0.20", ["wlan0"])
    assert sorted(network.plan.web_addresses()) == ["10.10.100.7", "127.0.0.1", "192.168.30.15"]


def test_interface_names_are_checked():
    assert network.parse_interface(" eth0.10 ") == "eth0.10"
    assert network.parse_interface("") == ""
    assert network.parse_web_interfaces("all") == "all"
    assert network.parse_web_interfaces("wlan0, eth1") == ["wlan0", "eth1"]
    for bad in ("eth0;reboot", "-x", "a" * 16, "eth 0"):
        with pytest.raises(ValueError):
            network.parse_interface(bad)


def test_console_discovery_only_asks_the_management_network(machine, monkeypatch):
    from headhunter import discovery

    sent = []

    class Transport:
        def sendto(self, data, address):
            sent.append(address[0])

        def close(self):
            pass

    async def endpoint(factory, local_addr, allow_broadcast):
        sent.append(("from", local_addr[0]))
        return Transport(), None

    network.configure("eth0.10", "eth0.20", "all")

    async def scenario():
        monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", endpoint)
        await discovery.discover_consoles(timeout=0.01, attempts=1)

    asyncio.run(scenario())
    assert sent == [("from", "192.168.30.15"), "192.168.30.255"]


def test_netaudio_is_held_to_the_dante_interface(machine, monkeypatch):
    from headhunter import dante

    environments = []

    class Process:
        returncode = 0

        async def communicate(self):
            return b"[]", b""

    async def start(*args, **kwargs):
        environments.append(kwargs.get("env"))
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    asyncio.run(dante.run_netaudio([], "subscription", "list"))
    network.configure("eth0.10", "eth0.20", "all")
    asyncio.run(dante.run_netaudio([], "subscription", "list"))
    assert environments[0] is None
    assert environments[1]["NETAUDIO_INTERFACE"] == "eth0.10"


def test_the_page_turns_away_requests_on_the_dante_interface(machine):
    import aiohttp

    from headhunter.web import WebServer
    from test_web import StubEngine

    network.configure("eth0.10", "eth0.20", "all")
    network.plan.interfaces = [*network.plan.interfaces,
                               network.Interface("dante-test", True, (("127.0.0.2", 8),))]
    network.plan.dante = "dante-test"

    async def scenario():
        server = WebServer(StubEngine(), port=0, host="127.0.0.2")
        await server.start()
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.2:{server.port}/api/status") as response:
                    return response.status
        finally:
            await server.stop()

    assert asyncio.run(scenario()) == 403


def test_dhcpcd_gets_a_block_for_the_dante_interface():
    text = "hostname\nclientid\n"
    added = root.apply_dhcpcd(text, "eth0.10", "eth0.20")
    assert added == text + "\n# Begin: set by Headhunter\n# The Dante interface must not become the default route.\n" \
                           "interface eth0.10\nnogateway\n# End: set by Headhunter\n"
    assert root.apply_dhcpcd(added, "eth0.11", "eth0.20").count("interface eth0.11") == 1  # Replaced, not added
    assert "eth0.10" not in root.apply_dhcpcd(added, "eth0.11", "eth0.20")
    assert root.apply_dhcpcd(added, None, None) == text  # Removed
    assert root.apply_dhcpcd(text, "eth0", "eth0") == text  # One interface for both needs its route


def test_the_root_helper_drops_the_route_only_if_another_remains(tmp_path):
    conf = tmp_path / "dhcpcd.conf"
    conf.write_text("hostname\n")
    commands = []

    def run(command, **kwargs):
        commands.append(command[1:])
        return subprocess.CompletedProcess(command, 0, json.dumps(ROUTES), "")

    done = root.dante_route("eth0.10", "eth0.20", conf, run)
    assert "nogateway" in conf.read_text() and (tmp_path / "dhcpcd.conf.headhunter-backup").read_text() == "hostname\n"
    assert ["-4", "route", "del", "default", "dev", "eth0.10"] in commands
    assert done[-1] == "Removed the default route through eth0.10; eth0.20 still has one"

    def only_dante(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, json.dumps(ROUTES[1:]), "")

    assert root.dante_route("eth0.10", "eth0.20", conf, only_dante)[-1].startswith("Kept the default route")
    for dante, mgmt in (("eth0.10", "eth0.10"), ("eth0;x", "eth0.20")):
        with pytest.raises(ValueError):
            root.dante_route(dante, mgmt, conf, run)


def test_the_engine_checks_and_saves_the_choice(machine, tmp_path):
    from test_engine import COMPACT, RACK, store_pairings

    from headhunter import engine
    from headhunter.store import Store

    path = tmp_path / "headhunter.db"
    store_pairings(path, RACK, COMPACT)

    async def scenario():
        running = engine.Engine([RACK, COMPACT], store_path=path)
        running.fix_dante_route = lambda: asyncio.sleep(0)  # No sudo in tests
        for args, message in (
            (("eth0.10", "", "all", 5), "both"),
            (("eth0.10", "eth0.10", "all", 5), "different"),
            (("eth9", "eth0.20", "all", 5), "no interface called eth9"),
            (("eth0.10", "eth0.20", ["eth0.10"], 5), "never offered on the Dante"),
            (("eth0.10", "eth0.20", "all", 0.5), "between 1 and 300"),
        ):
            with pytest.raises(ValueError, match=message):
                await running.save_network(*args)
        setup = await running.save_network("eth0.10", "eth0.20", ["wlan0"], 10)
        assert (setup["dante"], setup["mgmt"], setup["web"], setup["chosen"]) == ("eth0.10", "eth0.20", ["wlan0"], True)
        assert setup["dante_default_route"] and running.dante_poll_seconds == 10
        assert setup["route_command"].endswith("dante-route eth0.10 eth0.20")
        assert "eth0.10" in [i["name"] for i in setup["interfaces"]] and "lo" not in [i["name"] for i in setup["interfaces"]]

    asyncio.run(scenario())
    with Store(path) as store:
        settings = store.settings()
    assert (settings.dante_interface, settings.mgmt_interface, settings.web_interfaces) == ("eth0.10", "eth0.20", ["wlan0"])


def test_turning_the_gateway_removal_off_restores_dhcpcd(machine, tmp_path):
    from test_engine import COMPACT, RACK, store_pairings

    from headhunter import engine

    path = tmp_path / "headhunter.db"
    store_pairings(path, RACK, COMPACT)
    calls = []

    async def scenario():
        running = engine.Engine([RACK, COMPACT], store_path=path)

        async def fix():
            calls.append("fix")

        async def restore():
            calls.append("restore")

        running.fix_dante_route, running.restore_dante_route = fix, restore
        await running.save_network("eth0.10", "eth0.20", "all", 5)
        await asyncio.sleep(0)
        await running.save_network("eth0.10", "eth0.20", "all", 5, no_gateway=False)
        await asyncio.sleep(0)
        assert not running.dante_no_gateway and (await running.network_setup())["dante_no_gateway"] is False
        assert running.route_command(restore=True).endswith("dante-route-restore")

    asyncio.run(scenario())
    assert calls == ["fix", "restore"]


def _routes(calls):
    """A stand-in for subprocess.run with default routes through eth0.10 and eth0.20."""
    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(ROUTES))
    return run


def test_the_root_helper_does_the_services_request(tmp_path):
    conf, request, result = tmp_path / "dhcpcd.conf", tmp_path / "request.json", tmp_path / "result.json"
    conf.write_text("hostname\n")
    request.write_text(json.dumps({"id": "abc", "job": "dante-route", "dante": "eth0.10", "mgmt": "eth0.20"}))
    calls = []
    answer = root.answer_request(request, result, conf, _routes(calls))
    assert answer == json.loads(result.read_text())
    assert answer["ok"] and answer["id"] == "abc" and "interface eth0.10" in conf.read_text()
    request.write_text(json.dumps({"id": "def", "job": "dante-route-restore"}))
    assert root.answer_request(request, result, conf, _routes(calls))["ok"] and conf.read_text() == "hostname\n"


def test_the_root_helper_refuses_a_bad_request(tmp_path):
    conf, request, result = tmp_path / "dhcpcd.conf", tmp_path / "request.json", tmp_path / "result.json"
    conf.write_text("hostname\n")
    for body in ({"id": "a", "job": "dante-route", "dante": "eth0;x", "mgmt": "eth0.20"},
                 {"id": "b", "job": "dante-route", "dante": ["eth0.10"], "mgmt": "eth0.20"},
                 {"id": "c", "job": "reboot"}, ["not", "an", "object"]):
        request.write_text(json.dumps(body))
        assert not root.answer_request(request, result, conf, _routes([]))["ok"]
    request.write_text(" " * (root.MAX_REQUEST_BYTES + 1))
    assert "too long" in root.answer_request(request, result, conf, _routes([]))["lines"][0]
    # A link in the request's place is refused: the service's folder could point it anywhere
    secret = tmp_path / "secret"
    secret.write_text(json.dumps({"job": "dante-route-restore"}))
    request.unlink()
    request.symlink_to(secret)
    assert not root.answer_request(request, result, conf, _routes([]))["ok"]
    assert conf.read_text() == "hostname\n"


def test_the_service_asks_through_the_root_unit(machine, tmp_path, monkeypatch):
    from test_engine import COMPACT, RACK, store_pairings

    from headhunter import engine

    path = tmp_path / "headhunter.db"
    store_pairings(path, RACK, COMPACT)
    conf = tmp_path / "dhcpcd.conf"
    conf.write_text("hostname\n")
    monkeypatch.setattr(root, "REQUEST", tmp_path / "run" / "root-request.json")
    monkeypatch.setattr(root, "RESULT", tmp_path / "run-root" / "result.json")
    root.REQUEST.parent.mkdir()
    root.RESULT.parent.mkdir()
    monkeypatch.setenv("HEADHUNTER_ROOT_UNIT", "headhunter-root.service")
    started = []

    class Unit:
        """systemctl start headhunter-root.service, with headhunter-root doing the request."""
        returncode = 0

        async def communicate(self):
            root.answer_request(root.REQUEST, root.RESULT, conf, _routes([]))
            return b"", b""

    async def start(*command, **kwargs):
        started.append(command)
        return Unit()

    monkeypatch.setattr(engine.asyncio, "create_subprocess_exec", start)

    async def scenario():
        running = engine.Engine([RACK, COMPACT], store_path=path)
        network.configure("eth0.10", "eth0.20", "all")
        answer = await running.fix_dante_route()
        assert answer["ok"] and "Removed the default route through eth0.10" in answer["note"]
        assert started == [("systemctl", "start", "headhunter-root.service")]
        assert "interface eth0.10" in conf.read_text()
        root.RESULT.unlink()
        Unit.communicate = lambda self: asyncio.sleep(0, (b"", b"Interactive authentication required."))
        answer = await running.restore_dante_route()
        assert not answer["ok"] and "Run: sudo" in answer["note"]

    asyncio.run(scenario())
