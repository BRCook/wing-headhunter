"""The status page."""

import asyncio
import logging

import aiohttp
from conftest import login

from headhunter.web import LogBuffer, WebServer

STATUS = {
    "consoles": [
        {"name": "COMPACT", "role": "MASTER", "connected": True, "ip": "10.0.0.3", "gain_mode": True,
         "selected": {"strip": "CH 13", "preamp": "RACK L1", "gain": 12.5, "phantom": True}},
        {"name": "RACK", "role": "SLAVE", "connected": False, "ip": None},
    ],
    "writing": {"names": True, "gain": False},
}


class StubEngine:
    def __init__(self):
        self.current = STATUS

    def status(self):
        return self.current


async def started():
    logs = LogBuffer()
    server = WebServer(StubEngine(), port=0, host="127.0.0.1", logs=logs)
    await server.start()
    return server, logs, f"http://127.0.0.1:{server.port}"


def test_the_page_and_status_are_served():
    async def scenario():
        server, _, url = await started()
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.get(url + "/") as response:
                    assert response.status == 200
                    assert "<title>Headhunter</title>" in await response.text()
                async with session.get(url + "/api/status") as response:
                    assert await response.json() == STATUS
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_page_is_kept_up_to_date():
    async def scenario():
        server, logs, url = await started()
        logger = logging.getLogger("headhunter.test")
        logger.addHandler(logs)
        logger.setLevel(logging.INFO)
        try:
            logger.info("Before the page opened")
            async with aiohttp.ClientSession() as session, session.ws_connect(url + "/ws") as socket:
                backlog = await socket.receive_json()
                assert backlog["type"] == "log"
                assert backlog["lines"][-1]["message"] == "Before the page opened"
                assert (await socket.receive_json()) == {"type": "status", "status": STATUS}

                logger.warning("Something happened")
                line = await asyncio.wait_for(socket.receive_json(), 2)
                assert line["lines"][0]["message"] == "Something happened"
                assert line["lines"][0]["level"] == "warning"

                server.engine.current = {**STATUS, "writing": {"names": True, "gain": True}}
                update = await asyncio.wait_for(socket.receive_json(), 2)
                assert update["status"]["writing"]["gain"] is True
        finally:
            logger.removeHandler(logs)
            await server.stop()

    asyncio.run(scenario())


def test_stopping_does_not_wait_for_open_pages():
    async def scenario():
        server, _, url = await started()
        async with aiohttp.ClientSession() as session, session.ws_connect(url + "/ws") as socket:
            await socket.receive_json()
            await asyncio.wait_for(server.stop(), 2)
            async def until_closed():
                while (message := await socket.receive()).type not in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    pass  # Updates queued before the close

            await asyncio.wait_for(until_closed(), 2)

    asyncio.run(scenario())


class SetupEngine(StubEngine):
    def __init__(self):
        super().__init__()
        self.assigned = []

    async def button_setup(self, name):
        if name != "COMPACT":
            raise ValueError(f"No master console called {name!r}")
        return {"console": "COMPACT", "buttons": []}

    async def assign_button(self, name, role, button, gpio):
        if role not in ("gain", "phantom"):
            raise ValueError("The role must be gain or phantom")
        self.assigned.append((name, role, button.path, gpio))

    async def clear_button(self, name, button):
        self.assigned.append((name, "clear", button.path, None))


def test_the_setup_endpoints():
    async def scenario():
        engine = SetupEngine()
        server = WebServer(engine, port=0, host="127.0.0.1")
        await server.start()
        url = f"http://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.get(url + "/api/buttons/COMPACT") as response:
                    assert (await response.json())["console"] == "COMPACT"
                async with session.get(url + "/api/buttons/NOPE") as response:
                    assert response.status == 400 and "NOPE" in (await response.json())["error"]
                button = {"page": "U2", "number": 3, "row": "bu"}
                async with session.post(url + "/api/buttons/COMPACT/assign", json={**button, "role": "phantom", "gpio": "d"}) as response:
                    assert response.status == 200
                async with session.post(url + "/api/buttons/COMPACT/assign", json={**button, "role": "phantom", "gpio": "E"}) as response:
                    assert response.status == 400
                async with session.post(url + "/api/buttons/COMPACT/clear", json=button) as response:
                    assert response.status == 200
            assert engine.assigned == [("COMPACT", "phantom", "$ctl.user.U2.3.bu", 4), ("COMPACT", "clear", "$ctl.user.U2.3.bu", None)]
        finally:
            await server.stop()

    asyncio.run(scenario())


class ConsoleEngine(StubEngine):
    def __init__(self):
        super().__init__()
        self.saved = []

    async def console_setup(self):
        return {"consoles": [], "cards": [], "master": None, "slaves": [], "history": []}

    async def save_arrangement(self, master, slaves):
        if master and any(slave["console_mac"] == master["console_mac"] for slave in slaves):
            raise ValueError("Every console needs a different console")
        self.saved.append((master, slaves))
        return True

    async def use_arrangement(self, arrangement_id):
        if arrangement_id != 1:
            raise ValueError(f"No arrangement {arrangement_id}")
        self.saved.append(arrangement_id)

    async def network_setup(self):
        return {"interfaces": [], "dante": "", "mgmt": "", "web": "all", "chosen": False}

    async def save_network(self, dante, mgmt, web, no_gateway=True):
        if dante == mgmt:
            raise ValueError("The Dante and management interfaces must be different")
        self.saved.append(("network", dante, mgmt, web))
        return {"dante": dante, "mgmt": mgmt, "web": web, "chosen": True}

    async def set_follow_virgil(self, on):
        self.saved.append(("follow", on))
        return {"follow_virgil": on}

    async def fix_dante_route(self):
        return {"ok": False, "note": "Run: sudo headhunter-root dante-route eth0.10 eth0.20"}

    async def set_writing(self, names=None, gain=None):
        self.saved.append(("writing", names, gain))
        return {"names": bool(names), "gain": bool(gain)}

    def routing_consoles(self):
        return [{"mac": "rack-mac", "name": "RACK", "role": "SLAVE", "connected": True}]

    async def console_routing(self, mac):
        if mac != "rack-mac":
            raise ValueError("No such console")
        return {"console": "RACK", "outputs": [], "strips": [], "strip_choices": [], "sources": {}}

    async def change_routing(self, mac, changes):
        from headhunter import routing
        routing.check_changes(changes)
        self.saved.append(("routing", mac, changes))
        return {"failed": []}

    async def plan_dante_rename(self, dante_mac, name):
        if name == "bad name":
            raise ValueError("Dante names are 1 to 31 letters, digits and hyphens")
        return {"old": "WingRack", "new": name, "affected": [{"device": "WingCompact", "channels": [1, 2]}]}

    async def rename_dante(self, dante_mac, name):
        self.saved.append(("renamed", dante_mac, name))
        return {"new": name, "failed": []}


def test_the_console_endpoints():
    async def scenario():
        engine = ConsoleEngine()
        server = WebServer(engine, port=0, host="127.0.0.1")
        await server.start()
        url = f"http://127.0.0.1:{server.port}"
        master = {"console_mac": "a", "dante_mac": "b", "display_name": "MASTER"}
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.get(url + "/api/consoles") as response:
                    assert (await response.json())["history"] == []
                async with session.post(url + "/api/consoles", json={"master": master, "slaves": []}) as response:
                    assert (await response.json()) == {"ok": True, "changed": True}
                async with session.post(url + "/api/consoles", json={"master": master, "slaves": [master]}) as response:
                    assert response.status == 400 and "different console" in (await response.json())["error"]
                async with session.post(url + "/api/arrangements/1/use") as response:
                    assert response.status == 200
                async with session.post(url + "/api/arrangements/7/use") as response:
                    assert response.status == 400
            assert engine.saved == [(master, []), 1]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_dante_rename_endpoints():
    async def scenario():
        engine = ConsoleEngine()
        server = WebServer(engine, port=0, host="127.0.0.1")
        await server.start()
        url = f"http://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.post(url + "/api/dante/plan", json={"dante_mac": "d", "name": "Drums"}) as response:
                    assert (await response.json())["affected"] == [{"device": "WingCompact", "channels": [1, 2]}]
                async with session.post(url + "/api/dante/plan", json={"dante_mac": "d", "name": "bad name"}) as response:
                    assert response.status == 400 and "Dante names" in (await response.json())["error"]
                async with session.post(url + "/api/dante/plan", json={"name": "Drums"}) as response:
                    assert response.status == 400
                async with session.post(url + "/api/dante/rename", json={"dante_mac": "d", "name": "Drums"}) as response:
                    assert (await response.json()) == {"new": "Drums", "failed": []}
            assert engine.saved == [("renamed", "d", "Drums")]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_routing_endpoints():
    async def scenario():
        engine = ConsoleEngine()
        server = WebServer(engine, port=0, host="127.0.0.1")
        await server.start()
        url = f"http://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.get(url + "/api/routing") as response:
                    assert (await response.json())["consoles"][0]["name"] == "RACK"
                async with session.get(url + "/api/routing/console/rack-mac") as response:
                    assert (await response.json())["console"] == "RACK"
                async with session.get(url + "/api/routing/console/nobody") as response:
                    assert response.status == 400
                change = [{"path": "io.out.MOD.1.grp", "value": "LCL"}]
                async with session.post(url + "/api/routing/console/rack-mac", json={"changes": change}) as response:
                    assert (await response.json()) == {"failed": []}
                bad = [{"path": "ch.1.mute", "value": 1}]
                async with session.post(url + "/api/routing/console/rack-mac", json={"changes": bad}) as response:
                    assert response.status == 400 and "not a routing setting" in (await response.json())["error"]
                async with session.post(url + "/api/routing/console/rack-mac", json={"changes": "all"}) as response:
                    assert response.status == 400
            assert engine.saved == [("routing", "rack-mac", change)]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_writing_switches():
    async def scenario():
        engine = ConsoleEngine()
        server = WebServer(engine, port=0, host="127.0.0.1")
        await server.start()
        url = f"http://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.post(url + "/api/writing", json={"names": True}) as response:
                    assert (await response.json()) == {"names": True, "gain": False}
                async with session.post(url + "/api/writing", json={"gain": "yes"}) as response:
                    assert response.status == 400
            assert engine.saved == [("writing", True, None)]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_network_endpoints():
    async def scenario():
        engine = ConsoleEngine()
        server = WebServer(engine, port=0, host="127.0.0.1")
        await server.start()
        url = f"http://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.get(url + "/api/network") as response:
                    assert (await response.json())["chosen"] is False
                body = {"dante": "eth0.10", "mgmt": "eth0.20", "web": ["wlan0"]}
                async with session.post(url + "/api/network", json=body) as response:
                    assert (await response.json())["chosen"] is True
                async with session.post(url + "/api/network", json={**body, "mgmt": "eth0.10"}) as response:
                    assert response.status == 400 and "different" in (await response.json())["error"]
                async with session.post(url + "/api/network", json={**body, "web": "some"}) as response:
                    assert response.status == 400
                async with session.post(url + "/api/network/follow-virgil", json={"on": True}) as response:
                    assert (await response.json())["follow_virgil"] is True
                async with session.post(url + "/api/network/follow-virgil", json={"on": "yes"}) as response:
                    assert response.status == 400
                async with session.post(url + "/api/network/default-route", json={}) as response:
                    assert "headhunter-root" in (await response.json())["note"]
            assert engine.saved == [("network", "eth0.10", "eth0.20", ["wlan0"]), ("follow", True)]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_page_says_where_it_is_for_other_programs(tmp_path, monkeypatch):
    import json

    from headhunter import web

    public = tmp_path / "headhunter-public" / "web.json"
    monkeypatch.setattr(web, "PUBLIC_FILE", public)
    server = WebServer(StubEngine(), port=8048)
    server._publish()
    assert not public.exists()  # Only where the service's folder exists
    public.parent.mkdir()
    server._publish()
    assert json.loads(public.read_text()) == {"version": 1, "port": 8048, "https": False}
    assert public.stat().st_mode & 0o777 == 0o644
    server._unpublish()
    assert not public.exists()
