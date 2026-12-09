"""The web page's login, and netaudio's web UI behind it."""

import asyncio

import aiohttp
import pytest
from conftest import login
from fakenetaudio import serving
from test_web import ConsoleEngine

from headhunter import auth, web
from headhunter.web import WebServer

PASSWORD = "correct horse battery"


@pytest.fixture(scope="module")
def stored():
    return auth.hash_password(PASSWORD)


def test_passwords_are_checked_against_their_hash(stored):
    assert stored.startswith("scrypt$32768$8$3$")
    assert auth.check_password(PASSWORD, stored)
    assert not auth.check_password("wrong", stored)
    assert not auth.check_password(PASSWORD, None)
    assert not auth.check_password(PASSWORD, "md5$nope")


def test_a_session_ends_when_it_expires_or_the_password_changes():
    now = [0.0]
    sessions = auth.Sessions(clock=lambda: now[0])
    token = sessions.create("hash-1")
    assert sessions.valid(token, "hash-1")
    assert not sessions.valid(token, "hash-2")
    assert not sessions.valid(token, "hash-1")  # Ended for good
    token = sessions.create("hash-1")
    now[0] = auth.SESSION_LIFETIME + 1
    assert not sessions.valid(token, "hash-1")
    assert not sessions.valid(None, "hash-1") and not sessions.valid("made-up", "hash-1")


def test_guessing_is_slowed_down():
    now = [0.0]
    attempts = auth.Attempts(clock=lambda: now[0])
    for _ in range(auth.ATTEMPTS):
        assert not attempts.blocked("10.0.0.9")
        attempts.failed("10.0.0.9")
    assert attempts.blocked("10.0.0.9") and not attempts.blocked("10.0.0.10")
    now[0] = auth.ATTEMPT_WINDOW + 1
    assert not attempts.blocked("10.0.0.9")


class Engine(ConsoleEngine):
    def __init__(self, password=""):
        super().__init__()
        self.web_password = password
        self.netaudio_ui_port = 0  # Chosen by the system


def secure_server(tmp_path, password):
    return WebServer(Engine(password), port=0, host="127.0.0.1", tls_dir=tmp_path / "tls", https=True)


def test_changes_need_a_login(tmp_path, stored):
    async def scenario():
        server = secure_server(tmp_path, stored)
        await server.start()
        url = f"https://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as browser:
                change = {"json": {"on": True}}
                async with browser.post(url + "/api/network/follow-virgil", **change) as response:
                    assert response.status == 403  # No X-Headhunter-Request: another site's page can't send it
                headers = {auth.HEADER: "1"}
                async with browser.post(url + "/api/network/follow-virgil", headers=headers, **change) as response:
                    assert response.status == 401 and (await response.json())["login"]
                async with browser.post(url + "/api/login", headers=headers, json={"password": "wrong"}) as response:
                    assert response.status == 401
                async with browser.post(url + "/api/login", headers=headers, json={"password": PASSWORD}) as response:
                    assert response.status == 200 and (await response.json())["logged_in"]
                    cookie = response.cookies[auth.COOKIE]
                    assert cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Strict"
                signed_in = {**headers, "Cookie": f"{auth.COOKIE}={cookie.value}"}
                async with browser.get(url + "/api/session", headers=signed_in) as response:
                    assert (await response.json())["logged_in"]
                async with browser.post(url + "/api/network/follow-virgil", headers=signed_in, **change) as response:
                    assert response.status == 200
                elsewhere = {**signed_in, "Origin": "https://evil.example"}
                async with browser.post(url + "/api/network/follow-virgil", headers=elsewhere, **change) as response:
                    assert response.status == 403
                # A new password ends every session
                server.engine.web_password = auth.hash_password("another long password")
                async with browser.post(url + "/api/network/follow-virgil", headers=signed_in, **change) as response:
                    assert response.status == 401
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_without_a_password_changes_are_off(tmp_path):
    async def scenario():
        server = secure_server(tmp_path, "")
        await server.start()
        url = f"https://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False), headers={auth.HEADER: "1"}) as browser:
                async with browser.post(url + "/api/network/follow-virgil", json={"on": True}) as response:
                    assert response.status == 401 and "sudo headhunter password" in (await response.json())["error"]
                async with browser.post(url + "/api/login", json={"password": PASSWORD}) as response:
                    assert response.status == 409
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_wrong_passwords_lock_an_address_out(tmp_path, stored, monkeypatch):
    monkeypatch.setattr(auth, "check_password", lambda password, stored: password == PASSWORD)

    async def scenario():
        server = secure_server(tmp_path, stored)
        await server.start()
        url = f"https://127.0.0.1:{server.port}"
        try:
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False), headers={auth.HEADER: "1"}) as browser:
                for _ in range(auth.ATTEMPTS):
                    async with browser.post(url + "/api/login", json={"password": "wrong"}) as response:
                        assert response.status == 401
                async with browser.post(url + "/api/login", json={"password": PASSWORD}) as response:
                    assert response.status == 429
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_logging_in_needs_https(stored):
    async def scenario():
        server = WebServer(Engine(stored), port=0, host="127.0.0.1")  # Nowhere for a certificate
        await server.start()
        try:
            async with aiohttp.ClientSession(headers={auth.HEADER: "1"}) as browser:
                async with browser.post(f"http://127.0.0.1:{server.port}/api/login", json={"password": PASSWORD}) as response:
                    assert response.status == 409 and "HTTPS" in (await response.json())["error"]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_netaudios_ui_is_behind_the_login(tmp_path):
    async def scenario():
        async with serving():
            server = secure_server(tmp_path, "scrypt$a test password")
            await server.start()
            try:
                info = server._session_info(type("Request", (), {"cookies": {}})())
                port = info["netaudio"]["port"]
                assert port and not info["netaudio"]["virgil"] and info["virgil"] is None
                url = f"https://127.0.0.1:{port}"
                async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False)) as browser:
                    async with browser.get(url + "/devices") as response:
                        assert response.status == 401 and "Log in to Headhunter first" in await response.text()
                    signed_in = login(server)
                    async with browser.get(url + "/devices", headers={**signed_in, "NetAudio-API-Version": "2"}) as response:
                        assert response.status == 200 and "WingRack.local." in await response.json()
                        assert response.headers["X-Content-Type-Options"] == "nosniff"
                    # Another page can't use the cookie to change anything
                    from_elsewhere = {**signed_in, "NetAudio-API-Version": "2", "Sec-Fetch-Site": "same-site",
                                      "Sec-Fetch-Mode": "cors"}
                    async with browser.post(url + "/rename-device", headers=from_elsewhere,
                                            json={"device": "WingRack", "name": "Gotcha"}) as response:
                        assert response.status == 403
            finally:
                await server.stop()

    asyncio.run(scenario())


def test_with_virgil_running_the_button_opens_virgils_netaudio(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "virgil_active", lambda: True)

    async def scenario():
        server = secure_server(tmp_path, "scrypt$a test password")
        await server.start()
        try:
            info = server._session_info(type("Request", (), {"cookies": {}})())
            assert info["netaudio"] == {"port": 8742, "virgil": True}
            assert info["virgil"] == {"port": 443}
            assert server._netaudio_sites == {}
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_the_password_command_sets_the_password_and_https(tmp_path, monkeypatch, capsys):
    import argparse
    import getpass

    from headhunter import cli
    from headhunter.store import Store

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    typed = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(getpass, "getpass", lambda prompt: next(typed))
    cli.password(argparse.Namespace(clear=False))
    with Store() as store:
        settings = store.settings()
    assert auth.check_password(PASSWORD, settings.web_password) and settings.web_https
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "too short")
    with pytest.raises(SystemExit, match="at least 12"):
        cli.password(argparse.Namespace(clear=False))
    cli.password(argparse.Namespace(clear=True))
    with Store() as store:
        assert store.settings().web_password == ""
    assert "read-only" in capsys.readouterr().out
