"""Following Virgil's network choices."""

import asyncio
import json

import pytest

from headhunter import network, virgil
from test_network import machine  # noqa: F401  (the machine with a trunk port)

CHOICES = {"version": 1, "ptp_interface": "eth0.10", "mgmt_interface": "eth0.20", "web_interfaces": ["wlan0"],
           "manages_lease_names": True, "manages_gateway": True, "offers_interface_setup": True}


def test_virgils_file_is_trusted_only_while_virgil_runs(tmp_path):
    path = tmp_path / "network.json"
    path.write_text(json.dumps(CHOICES))
    with pytest.raises(virgil.NotAvailable, match="isn't running"):
        virgil.read(path, active=lambda: False)
    found = virgil.read(path, active=lambda: True)
    assert (found.dante, found.mgmt, found.web, found.manages_gateway) == ("eth0.10", "eth0.20", ["wlan0"], True)
    with pytest.raises(virgil.NotAvailable, match="isn't publishing"):
        virgil.read(tmp_path / "missing.json", active=lambda: True)


@pytest.mark.parametrize("change, message", [
    ({"version": 2}, "format"),
    ({"ptp_interface": ""}, "hasn't chosen"),
    ({"mgmt_interface": "eth0;reboot"}, "can't use"),
    ({"web_interfaces": ["ok", "bad name"]}, "can't use"),
])
def test_unexpected_contents_are_refused(change, message):
    with pytest.raises(virgil.NotAvailable, match=message):
        virgil.parse({**CHOICES, **change})


def test_the_engine_follows_virgil_and_keeps_its_own_choices(machine, tmp_path, monkeypatch):  # noqa: F811
    from test_engine import COMPACT, RACK, store_pairings

    from headhunter import engine, root
    from headhunter.store import Store

    path = tmp_path / "headhunter.db"
    store_pairings(path, RACK, COMPACT)
    published = {"choices": dict(CHOICES, ptp_interface="eth0.20", mgmt_interface="eth0.10", web_interfaces="all")}

    def read():
        if published["choices"] is None:
            raise virgil.NotAvailable("Virgil isn't running")
        return virgil.parse(published["choices"])

    monkeypatch.setattr(virgil, "read", read)
    monkeypatch.setattr(root, "has_block", lambda: False)
    calls = []

    async def scenario():
        running = engine.Engine([RACK, COMPACT], store_path=path)

        async def note(name):
            calls.append(name)

        running.fix_dante_route = lambda: note("fix")
        running.restore_dante_route = lambda: note("restore")
        await running.save_network("eth0.10", "eth0.20", ["wlan0"], 5)
        await asyncio.sleep(0)
        setup = await running.set_follow_virgil(True)
        assert (network.plan.dante, network.plan.mgmt, network.plan.web) == ("eth0.20", "eth0.10", "all")
        assert setup["follow_virgil"] and setup["virgil"]["manages_gateway"]
        assert setup["manual"] == {"dante": "eth0.10", "mgmt": "eth0.20", "web": ["wlan0"], "dante_no_gateway": True}
        # Virgil stops: the interfaces in use stay
        published["choices"] = None
        assert await running._follow_virgil()
        assert network.plan.dante == "eth0.20" and running.virgil_problem == "Virgil isn't running"
        # Back to Headhunter's own choices
        await running.set_follow_virgil(False)
        await asyncio.sleep(0)
        assert (network.plan.dante, network.plan.mgmt, network.plan.web) == ("eth0.10", "eth0.20", ["wlan0"])

    asyncio.run(scenario())
    assert "restore" not in calls[:2]  # No block of Headhunter's to take out
    with Store(path) as store:
        assert store.settings().dante_interface == "eth0.10"  # Never overwritten by Virgil's
