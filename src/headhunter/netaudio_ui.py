"""netaudio's web UI, behind Headhunter's login. Virgil serves it the same way.

The UI is passed through to brcook-netaudio's socket, where every caller has full control over the
Dante devices. It's served on its own HTTPS port, since the UI expects to be at the root of its
site. The session cookie a browser gets from Headhunter's page is sent to every port on the same
host, which lets a logged-in browser through. Since the cookie alone lets a request through,
requests that another page made are refused (see from_elsewhere).
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable

import aiohttp
from aiohttp import web

from headhunter import dante
from headhunter.auth import COOKIE

log = logging.getLogger(__name__)

VIRGIL_PORT = 8742  # Where Virgil serves netaudio's UI, behind its own login
VIRGIL_PAGE_PORT = 443  # Where Virgil serves its own page
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# Headers that belong to one connection, not the request or response itself
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length",
}


def _host_name(request: web.Request) -> str:
    host = request.host
    return host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]


def _login_page(request: web.Request, page_port: int, password_set: bool) -> web.Response:
    # The host comes from the request's Host header, so it's escaped before it goes into the page
    link = html.escape(f"https://{_host_name(request)}:{page_port}/", quote=True)
    advice = (f"<p><a href='{link}'>Open Headhunter and log in</a>, then come back here.</p>" if password_set else
              "<p>No password is set. On the machine running Headhunter, run: <code>sudo headhunter password</code></p>")
    page = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width, initial-scale=1'>"
        "<title>Log in to Headhunter</title><body style='font-family:system-ui,sans-serif;max-width:32rem;"
        "margin:3rem auto;padding:0 1rem'><h1>Log in to Headhunter first</h1><p>netaudio can change Dante "
        f"devices' settings. Log in to Headhunter to use it.</p>{advice}</body>"
    )
    return web.Response(text=page, content_type="text/html", status=401)


def from_elsewhere(request: web.Request) -> bool:
    """Whether another origin's page made this request, using the browser's cookie behind the person's back.

    The session cookie's SameSite setting only keeps out other sites: Headhunter's page on another port
    of this host counts as the same site. So this checks what the browser says about where a request
    came from:

    - Sec-Fetch-Site (every current browser sends it): "same-origin" is netaudio's page, and "none" is
      the person's doing, such as typing the address. Another origin's page may only open netaudio's
      page, as Headhunter's link does: a GET that navigates.
    - Origin, for browsers without Sec-Fetch-Site: on anything that could change something, it must be
      this host and port.
    """
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site not in ("same-origin", "none"):
        if not (request.method == "GET" and request.headers.get("Sec-Fetch-Mode") == "navigate"):
            return True
    origin = request.headers.get("Origin")
    return request.method not in SAFE_METHODS and origin is not None and origin != f"https://{request.host}"


def proxy_app(logged_in: Callable[[str | None], bool], password_set: Callable[[], bool],
              page_port: Callable[[], int], middlewares: tuple = ()) -> web.Application:
    """netaudio's web UI and API, for browsers logged in to Headhunter."""
    sessions: dict[str, aiohttp.ClientSession] = {}  # Socket path -> session

    def session() -> aiohttp.ClientSession:
        if dante.socket_path not in sessions:
            # Responses pass through untouched, gzip and all, and a live event stream never times out
            sessions[dante.socket_path] = aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=dante.socket_path), auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=None, connect=5, sock_read=None))
        return sessions[dante.socket_path]

    async def stop(app: web.Application) -> None:
        for client in sessions.values():
            await client.close()

    async def proxy(request: web.Request) -> web.StreamResponse:
        if not logged_in(request.cookies.get(COOKIE)):
            return _login_page(request, page_port(), password_set())
        if from_elsewhere(request):
            log.warning("Refused a request for netaudio's %s that another page made (%s)", request.path,
                        request.headers.get("Origin") or request.headers.get("Sec-Fetch-Site"))
            return web.Response(text="Refused: this request didn't come from netaudio's page.", status=403)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP and k.lower() != "cookie"}
        headers["X-Forwarded-Proto"] = "https"
        body = await request.read() if request.can_read_body else None
        try:
            reply_context = session().request(request.method, "http://localhost" + request.path_qs, headers=headers,
                                              data=body, allow_redirects=False)
            reply = await reply_context.__aenter__()
        except (aiohttp.ClientConnectionError, OSError, TimeoutError) as error:
            log.warning("Couldn't reach netaudio for %s: %s", request.path, error)
            return web.Response(text=f"netaudio isn't answering at {dante.socket_path}.", status=502)
        try:
            response = web.StreamResponse(status=reply.status, reason=reply.reason)
            for key, value in reply.headers.items():
                if key.lower() not in HOP_BY_HOP:
                    response.headers.add(key, value)
            await response.prepare(request)
            try:
                async for chunk in reply.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
            except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                pass  # The browser went away, such as by closing a live event stream
            except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError) as error:
                log.info("netaudio stopped mid-reply for %s: %s", request.path, error)
            return response
        finally:
            await reply_context.__aexit__(None, None, None)

    async def protect(request: web.Request, response: web.StreamResponse) -> None:
        """Every reply: no page elsewhere may frame netaudio's UI with the session cookie attached, and
        nothing is sniffed as another type. This policy is added beside netaudio's: browsers enforce both."""
        response.headers.add("Content-Security-Policy", "frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"

    app = web.Application(client_max_size=4 * 1024 * 1024, middlewares=middlewares)
    app.on_cleanup.append(stop)
    app.on_response_prepare.append(protect)
    app.router.add_route("*", "/{tail:.*}", proxy)
    return app
