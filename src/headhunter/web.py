"""The web page, served by headhunter run.

The page loads once, then a WebSocket keeps it up to date: the status whenever
it changes, and every log line as it happens. Everything is served from here,
so the page works on a show network with no internet.
"""

import asyncio
import collections
import contextlib
import logging
import socket
import ssl
from importlib import resources
from pathlib import Path

from aiohttp import WSCloseCode, WSMsgType, web

from headhunter import network, tls

log = logging.getLogger(__name__)

STATUS_CHECK_SECONDS = 0.25
LISTEN_CHECK_SECONDS = 2.0  # How often the addresses to listen on are checked against the interfaces
LOG_LINES_KEPT = 300


class LogBuffer(logging.Handler):
    """Keeps recent log lines, and passes new ones to every open page."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: collections.deque[dict] = collections.deque(maxlen=LOG_LINES_KEPT)
        self.listeners: set[asyncio.Queue] = set()
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        line = {
            "time": self.formatter.formatTime(record, "%H:%M:%S") if self.formatter else "",
            "level": record.levelname.lower(),
            "message": self.format(record).splitlines()[0],
        }
        self.lines.append(line)
        for queue in self.listeners:
            queue.put_nowait(line)


@web.middleware
async def interface_guard(request: web.Request, handler):
    """Turn away a request that arrives on an interface the page isn't offered on. Headhunter only
    listens on the allowed interfaces' addresses; this is a second check."""
    sockname = request.transport.get_extra_info("sockname") if request.transport else None
    if sockname and network.plan.chosen:
        address = sockname[0]
        interface = network.plan.interface_of(address)
        loopback = interface is None and address.startswith("127.")
        if not loopback and not network.plan.web_allowed(interface):
            raise web.HTTPForbidden(text="Headhunter's page isn't offered on this interface.\n")
    return await handler(request)


class WebServer:
    def __init__(self, engine, port: int, host: str | None = None, logs: LogBuffer | None = None,
                 tls_dir: Path | None = None, https: bool = False, web_name: str = "headhunter") -> None:
        """host None follows the chosen web interfaces; a host such as 127.0.0.1 is used as given.
        With https, the page is served with the certificate in tls_dir."""
        self.engine = engine
        self.port = port
        self.host = host
        self.tls_dir = tls_dir
        self.web_name = web_name
        self.ssl_context: ssl.SSLContext | None = None
        self.tls_error: str | None = None  # Why HTTPS couldn't be turned on
        if https:
            self._turn_on_https()
        self.logs = logs or LogBuffer()
        self._runner: web.AppRunner | None = None
        self._sites: dict[str, web.TCPSite] = {}  # Listening address -> site
        self._watcher: asyncio.Task | None = None
        self._sockets: set[web.WebSocketResponse] = set()  # Open pages

    async def start(self) -> None:
        app = web.Application(middlewares=[interface_guard])
        app.router.add_get("/", self._page)
        app.router.add_get("/api/status", self._status)
        app.router.add_get("/ws", self._websocket)
        app.router.add_get("/api/consoles", self._consoles)
        app.router.add_post("/api/consoles", self._save_consoles)
        app.router.add_post("/api/arrangements/{id}/use", self._use_arrangement)
        app.router.add_post("/api/writing", self._set_writing)
        app.router.add_get("/api/web", self._web_setup)
        app.router.add_post("/api/web/https", self._set_https)
        app.router.add_post("/api/web/certificate", self._import_certificate)
        app.router.add_post("/api/web/certificate/remove", self._remove_certificate)
        app.router.add_get("/api/network", self._network)
        app.router.add_post("/api/network", self._save_network)
        app.router.add_post("/api/network/default-route", self._fix_dante_route)
        app.router.add_post("/api/network/follow-virgil", self._follow_virgil)
        app.router.add_get("/api/routing", self._routing_consoles)
        app.router.add_get("/api/routing/console/{mac}", self._console_routing)
        app.router.add_post("/api/routing/console/{mac}", self._change_routing)
        app.router.add_post("/api/dante/plan", self._plan_dante_rename)
        app.router.add_post("/api/dante/rename", self._rename_dante)
        app.router.add_get("/api/buttons/{console}", self._buttons)
        app.router.add_post("/api/buttons/{console}/assign", self._assign)
        app.router.add_post("/api/buttons/{console}/clear", self._clear)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        if self.host is not None:
            await self._listen([self.host], strict=True)
        else:
            await self._listen(self.listen_addresses(), strict=True)
            self._watcher = asyncio.create_task(self._follow_interfaces())

    # --- HTTPS ------------------------------------------------------------------------------------

    @property
    def scheme(self) -> str:
        return "https" if self.ssl_context else "http"

    def names(self) -> list[str]:
        """The names and addresses people reach the page by, which a certificate should cover."""
        host = socket.gethostname()
        addresses = network.plan.web_addresses() or [a for i in network.plan.interfaces if not i.loopback for a in i.ips]
        return list(dict.fromkeys([f"{self.web_name}.local", host, f"{host}.local",
                                   *(a for a in addresses if not a.startswith("127."))]))

    def _turn_on_https(self) -> bool:
        if self.tls_dir is None:
            self.tls_error = "There is nowhere to keep a certificate"
            return False
        try:
            tls.ensure_self_signed(self.tls_dir, [f"{self.web_name}.local", socket.gethostname(),
                                                  f"{socket.gethostname()}.local"])
            self.ssl_context = tls.server_context(self.tls_dir)
        except (tls.TlsError, OSError, ssl.SSLError) as error:
            self.tls_error = str(error)
            log.warning("Serving the page without HTTPS: %s", error)
            return False
        self.tls_error = None
        return True

    async def _relisten(self) -> None:
        """Listen again on every address, after the reply that asked for it has gone."""
        await asyncio.sleep(0.5)
        addresses = list(self._sites)
        for address in addresses:
            await self._sites.pop(address).stop()
        await self._listen(addresses)

    def _web_info(self) -> dict:
        info = {"https": self.ssl_context is not None, "error": self.tls_error, "names": self.names(),
                "certificate": None}
        if self.tls_dir is not None and tls.active_paths(self.tls_dir)[0].is_file():
            with contextlib.suppress(tls.TlsError):
                info["certificate"] = tls.describe(self.tls_dir, self.names())
        return info

    async def _web_setup(self, request: web.Request) -> web.Response:
        return web.json_response(self._web_info())

    async def _set_https(self, request: web.Request) -> web.Response:
        try:
            on = (await request.json()).get("on")
            if not isinstance(on, bool):
                raise ValueError("on must be true or false")
        except (ValueError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        if on and self.ssl_context is None and not self._turn_on_https():
            return web.json_response({"error": f"HTTPS couldn't be turned on: {self.tls_error}"}, status=400)
        if not on:
            self.ssl_context = None
        await self.engine.save_setting("web_https", "on" if on else "off")
        log.info("The page is now served over %s", self.scheme.upper())
        asyncio.ensure_future(self._relisten())
        return web.json_response(self._web_info())

    async def _import_certificate(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            if self.tls_dir is None:
                raise tls.TlsError("There is nowhere to keep a certificate")
            tls.import_custom(self.tls_dir, str(body.get("cert") or ""), str(body.get("key") or ""), self.names())
        except (tls.TlsError, ValueError, TypeError, OSError) as error:
            return web.json_response({"error": str(error)}, status=400)
        if self.ssl_context is not None:
            tls.reload(self.ssl_context, self.tls_dir)
        log.info("Imported a certificate for the page")
        return web.json_response(self._web_info())

    async def _remove_certificate(self, request: web.Request) -> web.Response:
        if self.tls_dir is not None and tls.remove_custom(self.tls_dir):
            if self.ssl_context is not None:
                tls.reload(self.ssl_context, self.tls_dir)
            log.info("Removed the imported certificate; the page uses its self-signed certificate again")
        return web.json_response(self._web_info())

    @staticmethod
    def listen_addresses() -> list[str]:
        """Every address on the allowed interfaces, and loopback; every address before interfaces are chosen."""
        addresses = network.plan.web_addresses()
        if addresses is None:
            return ["0.0.0.0"]
        return sorted({"127.0.0.1", *addresses})

    async def _listen(self, addresses: list[str], strict: bool = False) -> None:
        """Listen on exactly these addresses. strict raises if one can't be listened on."""
        for address in [a for a in self._sites if a not in addresses]:
            await self._sites.pop(address).stop()
            log.info("Stopped serving the page on %s", address)
        for address in [a for a in addresses if a not in self._sites]:
            site = web.TCPSite(self._runner, address, self.port, ssl_context=self.ssl_context)
            try:
                await site.start()
            except OSError as error:
                if strict:
                    raise
                log.warning("Could not serve the page on %s: %s", address, error.strerror or error)
                continue
            if self.port == 0:  # Chosen by the system, as in tests
                self.port = site._server.sockets[0].getsockname()[1]
            if self._sites:
                log.info("Serving the page on %s", address)
            self._sites[address] = site

    async def _follow_interfaces(self) -> None:
        while True:
            await asyncio.sleep(LISTEN_CHECK_SECONDS)
            wanted = self.listen_addresses()
            if set(wanted) != set(self._sites):
                await self._listen(wanted)

    async def stop(self) -> None:
        if self._watcher is not None:
            self._watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watcher
        # Open pages never close on their own, so close them; otherwise stopping waits for them
        for socket in list(self._sockets):
            await socket.close(code=WSCloseCode.GOING_AWAY, message=b"Headhunter stopped")
        if self._runner is not None:
            await self._runner.cleanup()

    async def _page(self, request: web.Request) -> web.Response:
        html = resources.files("headhunter").joinpath("web/index.html").read_text()
        return web.Response(text=html, content_type="text/html")

    async def _status(self, request: web.Request) -> web.Response:
        return web.json_response(self.engine.status())

    async def _consoles(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(await self.engine.console_setup())
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _save_consoles(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            changed = await self.engine.save_arrangement(body.get("master"), list(body.get("slaves") or []))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"ok": True, "changed": changed})

    async def _use_arrangement(self, request: web.Request) -> web.Response:
        try:
            await self.engine.use_arrangement(int(request.match_info["id"]))
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"ok": True})

    async def _network(self, request: web.Request) -> web.Response:
        return web.json_response(await self.engine.network_setup())

    async def _save_network(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            web_interfaces = body.get("web", "all")
            if web_interfaces != "all" and not (isinstance(web_interfaces, list)
                                                and all(isinstance(n, str) for n in web_interfaces)):
                raise ValueError('web must be "all" or a list of interface names')
            no_gateway = body.get("dante_no_gateway", True)
            if not isinstance(no_gateway, bool):
                raise ValueError("dante_no_gateway must be true or false")
            result = await self.engine.save_network(str(body.get("dante") or ""), str(body.get("mgmt") or ""),
                                                    web_interfaces, float(body.get("dante_poll_seconds", 5)),
                                                    no_gateway)
            return web.json_response(result)
        except (ValueError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _follow_virgil(self, request: web.Request) -> web.Response:
        try:
            on = (await request.json()).get("on")
            if not isinstance(on, bool):
                raise ValueError("on must be true or false")
            return web.json_response(await self.engine.set_follow_virgil(on))
        except (ValueError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _fix_dante_route(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(await self.engine.fix_dante_route())
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _set_writing(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            flags = {key: body.get(key) for key in ("names", "gain")}
            if any(value is not None and not isinstance(value, bool) for value in flags.values()):
                raise ValueError("names and gain must be true or false")
            return web.json_response(await self.engine.set_writing(**flags))
        except (ValueError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _routing_consoles(self, request: web.Request) -> web.Response:
        return web.json_response({"consoles": self.engine.routing_consoles()})

    async def _console_routing(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(await self.engine.console_routing(request.match_info["mac"]))
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _change_routing(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            changes = body["changes"]
            if not isinstance(changes, list):
                raise ValueError("changes must be a list")
            return web.json_response(await self.engine.change_routing(request.match_info["mac"], changes))
        except (ValueError, KeyError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _plan_dante_rename(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            return web.json_response(await self.engine.plan_dante_rename(str(body["dante_mac"]), str(body["name"])))
        except (ValueError, KeyError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _rename_dante(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            return web.json_response(await self.engine.rename_dante(str(body["dante_mac"]), str(body["name"])))
        except (ValueError, KeyError, TypeError) as error:
            return web.json_response({"error": str(error)}, status=400)

    async def _buttons(self, request: web.Request) -> web.Response:
        try:
            return web.json_response(await self.engine.button_setup(request.match_info["console"]))
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)

    @staticmethod
    async def _button_from(request: web.Request) -> tuple[dict, "controls.Button"]:
        from headhunter import controls

        body = await request.json()
        return body, controls.Button(str(body["page"]), int(body["number"]), str(body["row"]))

    async def _assign(self, request: web.Request) -> web.Response:
        from headhunter.buttons import gpio_number

        try:
            body, button = await self._button_from(request)
            await self.engine.assign_button(request.match_info["console"], body["role"], button, gpio_number(body["gpio"]))
        except (ValueError, KeyError, TypeError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"ok": True})

    async def _clear(self, request: web.Request) -> web.Response:
        try:
            _, button = await self._button_from(request)
            await self.engine.clear_button(request.match_info["console"], button)
        except (ValueError, KeyError, TypeError, RuntimeError) as error:
            return web.json_response({"error": str(error)}, status=400)
        return web.json_response({"ok": True})

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse(heartbeat=20)
        await socket.prepare(request)
        self._sockets.add(socket)
        queue: asyncio.Queue = asyncio.Queue()
        self.logs.listeners.add(queue)
        try:
            await socket.send_json({"type": "log", "lines": list(self.logs.lines)})
            last = None
            reader = asyncio.create_task(self._drain(socket))
            while not socket.closed and not reader.done():
                status = self.engine.status()
                if status != last:
                    await socket.send_json({"type": "status", "status": status})
                    last = status
                lines = []
                try:
                    lines.append(await asyncio.wait_for(queue.get(), STATUS_CHECK_SECONDS))
                    while not queue.empty():
                        lines.append(queue.get_nowait())
                except TimeoutError:
                    pass
                if lines:
                    await socket.send_json({"type": "log", "lines": lines})
            reader.cancel()
        except (ConnectionResetError, RuntimeError):
            pass  # The page was closed
        finally:
            self.logs.listeners.discard(queue)
            self._sockets.discard(socket)
        return socket

    @staticmethod
    async def _drain(socket: web.WebSocketResponse) -> None:
        """Read (and ignore) anything the page sends, so a closed page is noticed."""
        async for message in socket:
            if message.type == WSMsgType.ERROR:
                break
