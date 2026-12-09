"""The web page's HTTPS certificate: self-signed, imported, and switching HTTPS on and off."""

import asyncio
import ssl
import subprocess

import aiohttp
from conftest import login
import pytest

from headhunter import tls
from headhunter.web import WebServer
from test_web import StubEngine


def make_certificate(directory, name, alt="IP:127.0.0.1", days=30):
    """A certificate and key from openssl, as an imported certificate would be."""
    cert, key = directory / f"{name}.pem", directory / f"{name}.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", str(days), "-subj", f"/CN={name}", "-addext", f"subjectAltName={alt}",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    return cert.read_text(), key.read_text()


class SettingEngine(StubEngine):
    def __init__(self):
        super().__init__()
        self.settings = []

    async def save_setting(self, key, text):
        self.settings.append((key, text))


def test_a_self_signed_certificate_is_made_once(tmp_path):
    directory = tmp_path / "tls"
    tls.ensure_self_signed(directory, ["headhunter.local", "box"])
    cert, key = tls.self_signed_paths(directory)
    first = cert.read_text()
    assert oct(key.stat().st_mode & 0o777) == "0o600" and oct(directory.stat().st_mode & 0o777) == "0o700"
    tls.ensure_self_signed(directory, ["other"])
    assert cert.read_text() == first  # Kept
    info = tls.describe(directory, ["headhunter.local", "192.168.30.15"])
    assert info["self_signed"] and not info["custom"]
    assert info["covered"] == ["headhunter.local"] and info["warnings"] == []


def test_an_imported_certificate_is_checked_then_used(tmp_path):
    directory = tmp_path / "tls"
    tls.ensure_self_signed(directory, ["headhunter.local"])
    cert, key = make_certificate(tmp_path, "imported")
    _, other_key = make_certificate(tmp_path, "other")
    with pytest.raises(tls.TlsError, match="doesn't belong"):
        tls.import_custom(directory, cert, other_key, ["127.0.0.1"])
    with pytest.raises(tls.TlsError, match="isn't a PEM certificate"):
        tls.import_custom(directory, "hello", key, ["127.0.0.1"])
    assert not tls.has_custom(directory)
    info = tls.import_custom(directory, cert, key, ["headhunter.local", "127.0.0.1"])
    assert info["custom"] and info["subject"] == "imported" and info["covered"] == ["127.0.0.1"]
    assert "expires within 30 days" in " ".join(info["warnings"])
    assert oct(tls.custom_paths(directory)[1].stat().st_mode & 0o777) == "0o600"
    assert tls.remove_custom(directory) and not tls.has_custom(directory)
    assert not tls.remove_custom(directory)


def test_a_certificate_covering_none_of_the_names_is_flagged(tmp_path):
    cert, key = make_certificate(tmp_path, "elsewhere", alt="DNS:example.org", days=400)
    info = tls.import_custom(tmp_path / "tls", cert, key, ["headhunter.local"])
    assert info["warnings"] == ["It covers none of Headhunter's names or addresses, so browsers will reject it"]
    assert tls.covers({"names": ["DNS:*.example.org"]}, "box.example.org")
    assert not tls.covers({"names": ["DNS:*.example.org"]}, "example.org")


def fetch(url, cafile=None):
    async def get():
        context = ssl.create_default_context(cafile=cafile) if cafile else False
        async with aiohttp.ClientSession() as session:
            async with session.get(url, ssl=context) as response:
                return response.status, await response.json()
    return get()


def test_the_page_is_served_over_https(tmp_path):
    async def scenario():
        engine = SettingEngine()
        server = WebServer(engine, port=0, host="127.0.0.1", tls_dir=tmp_path / "tls", https=True)
        await server.start()
        base = f"127.0.0.1:{server.port}"
        try:
            status, info = await fetch(f"https://{base}/api/web")
            assert status == 200 and info["https"] and info["certificate"]["self_signed"]
            # An imported certificate is used for new connections at once
            cert, key = make_certificate(tmp_path, "imported", alt="IP:127.0.0.1", days=400)
            async with aiohttp.ClientSession(headers=login(server)) as session:
                async with session.post(f"https://{base}/api/web/certificate", json={"cert": cert, "key": key},
                                        ssl=False) as response:
                    assert (await response.json())["certificate"]["custom"]
            status, _ = await fetch(f"https://{base}/api/status", cafile=str(tmp_path / "imported.pem"))
            assert status == 200
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_setting_a_password_turns_https_on(tmp_path):
    from headhunter.store import Settings

    async def scenario():
        server = WebServer(SettingEngine(), port=0, host="127.0.0.1", tls_dir=tmp_path / "tls")
        await server.start()
        base = f"127.0.0.1:{server.port}"
        try:
            assert (await fetch(f"http://{base}/api/session"))[1]["https"] is False
            # headhunter password sets the hash and web_https; the running engine applies them
            server.engine.web_password = "scrypt$a test password"
            server._settings_changed(Settings(web_https=True))
            await asyncio.sleep(1.0)
            status, session = await fetch(f"https://{base}/api/session")
            assert status == 200 and session["https"] and session["password_set"] and not session["logged_in"]
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_without_a_place_for_certificates_the_page_stays_on_http(tmp_path):
    server = WebServer(StubEngine(), port=0, host="127.0.0.1", tls_dir=None, https=True)
    assert server.scheme == "http" and server.tls_error


def test_the_root_helper_restores_dhcpcd(tmp_path):
    from headhunter import root

    conf = tmp_path / "dhcpcd.conf"
    conf.write_text(root.apply_dhcpcd("hostname\n", "eth0.10", "eth0.20"))
    assert root.restore(conf) and conf.read_text() == "hostname\n"
    assert root.restore(conf) == []  # Nothing left to take out
    assert root.restore(tmp_path / "missing.conf") == []
