"""A stand-in for brcook-netaudio's daemon: netaudio's API version 2 on a Unix socket.

It holds device records in netaudio 3's shape, from tests/fixtures/devices.json, and answers the
requests Headhunter makes. Renames and subscriptions change the records and go out as events.
"""

import asyncio
import contextlib
import copy
import json
import shutil
import tempfile
from pathlib import Path

from aiohttp import web

from headhunter import dante

FIXTURES = Path(__file__).parent / "fixtures"


def load_devices() -> dict:
    """Ben's two Wings, every input subscribed, and a stage box that isn't a Wing."""
    return json.loads((FIXTURES / "devices.json").read_text())


def devices_for(*pairings) -> dict:
    """The fixture's devices, with each paired card's MAC address set to the pairing's."""
    devices = load_devices()
    for pairing in pairings:
        for record in devices.values():
            if record["name"] == pairing.dante_name:
                record["mac_address"] = pairing.dante_mac
    return devices


def fixture_subscriptions() -> list[dante.Subscription]:
    return dante.subscriptions(load_devices())


class FakeNetaudio:
    def __init__(self, path: Path, devices: dict | None = None):
        self.path = str(path)
        self.devices = load_devices() if devices is None else devices
        self.interface = {"name": "eth0.10", "source": "preference", "address": "192.168.20.5",
                          "state": "watching", "changeable": True, "interfaces": []}
        self.requests: list[tuple[str, str, dict | None]] = []
        self.refuse_subscriptions = 0  # How many subscriptions to refuse before accepting them
        self.update_info: dict | None = {"enabled": True, "running": "3.0.0", "latest": "3.0.0", "available": False,
                                         "url": None, "checked": "2026-12-08T12:00:00Z", "error": None}  # None: too old
        self._streams: list[asyncio.Queue] = []
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application(middlewares=[self._version])
        app.router.add_get("/devices", self._devices)
        app.router.add_get("/dante-interface", self._interface)
        app.router.add_get("/events", self._events)
        app.router.add_get("/updates", self._updates)
        app.router.add_post("/rename-device", self._rename)
        app.router.add_post("/subscribe", self._subscribe)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.UnixSite(self._runner, self.path).start()

    async def stop(self) -> None:
        for queue in self._streams:
            queue.put_nowait(None)
        await self._runner.cleanup()

    def publish(self, event: dict) -> None:
        for queue in self._streams:
            queue.put_nowait(event)

    def update(self, record: dict) -> None:
        self.devices[record["server_name"]] = record
        self.publish({"event": "device_updated", "server_name": record["server_name"], "device": copy.deepcopy(record)})

    def find(self, selector: str) -> dict | None:
        mac = dante.normal_mac(selector)
        return next((r for r in self.devices.values()
                     if selector in (r["name"], r["server_name"]) or dante.normal_mac(r.get("mac_address")) == mac), None)

    @web.middleware
    async def _version(self, request: web.Request, handler):
        if request.headers.get("NetAudio-API-Version") != "2" and request.query.get("api_version") != "2":
            return web.json_response({"error": "Select API version 2"}, status=400)
        body = await request.json() if request.can_read_body else None
        self.requests.append((request.method, request.path, body))
        return await handler(request)

    async def _devices(self, request: web.Request) -> web.Response:
        return web.json_response(self.devices)

    async def _interface(self, request: web.Request) -> web.Response:
        return web.json_response(self.interface)

    async def _updates(self, request: web.Request) -> web.Response:
        if self.update_info is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(self.update_info)

    async def _events(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        queue: asyncio.Queue = asyncio.Queue()
        self._streams.append(queue)
        try:
            snapshot = {"event": "snapshot", "devices": copy.deepcopy(self.devices), "revision": "1"}
            await response.write(f"data: {json.dumps(snapshot)}\n\n".encode())
            while (event := await queue.get()) is not None:
                await response.write(f"data: {json.dumps(event)}\n\n".encode())
        finally:
            self._streams.remove(queue)
        return response

    async def _rename(self, request: web.Request) -> web.Response:
        body = self.requests[-1][2]
        record = self.find(body["device"])
        if record is None:
            return web.json_response({"error": "device not found"}, status=404)
        old_name, old_key = record["name"], record["server_name"]
        record = {**copy.deepcopy(record), "name": body["name"], "server_name": f"{body['name']}.local."}
        del self.devices[old_key]
        self.publish({"event": "device_removed", "server_name": old_key})
        self.devices[record["server_name"]] = record
        self.publish({"event": "device_discovered", "server_name": record["server_name"], "device": record})
        # Subscriptions to the old name no longer resolve
        for other in list(self.devices.values()):
            changed = False
            for entry in other["subscriptions"]:
                if entry.get("tx_device") == old_name:
                    entry["status"] = {"state": "unresolved", "label": "Unresolved"}
                    changed = True
            if changed:
                self.update(other)
        return web.json_response({"success": True})

    async def _subscribe(self, request: web.Request) -> web.Response:
        body = self.requests[-1][2]
        if self.refuse_subscriptions:
            self.refuse_subscriptions -= 1
            return web.json_response({"error": "transmitter not found"}, status=409)
        receiver, transmitter = self.find(body["rx_device"]), self.find(body["tx_device"])
        if receiver is None or transmitter is None:
            return web.json_response({"error": "device not found"}, status=404)
        names = {c.get("name") for c in transmitter["channels"]["transmitters"].values()}
        state = "connected" if body["tx_channel"] in names else "unresolved"
        receiver = copy.deepcopy(receiver)
        receiver["subscriptions"] = [e for e in receiver["subscriptions"] if e["rx_channel_number"] != body["rx_channel"]]
        receiver["subscriptions"].append({"rx_channel_number": body["rx_channel"], "rx_device": receiver["name"],
                                          "tx_device": transmitter["name"], "tx_channel": body["tx_channel"],
                                          "status": {"state": state}})
        self.update(receiver)
        return web.json_response({"success": True})


@contextlib.asynccontextmanager
async def serving(devices: dict | None = None):
    """A FakeNetaudio, with Headhunter pointed at its socket. The socket's folder is short: a Unix
    socket's path is limited to 107 bytes."""
    folder = tempfile.mkdtemp(prefix="netaudio-", dir="/tmp")
    fake = FakeNetaudio(Path(folder) / "api.sock", devices)
    await fake.start()
    previous = dante.socket_path
    dante.configure(fake.path)
    try:
        yield fake
    finally:
        dante.configure(previous)
        await fake.stop()
        shutil.rmtree(folder, ignore_errors=True)
