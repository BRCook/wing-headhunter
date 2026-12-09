import pytest


@pytest.fixture(autouse=True)
def no_virgil(monkeypatch):
    """Virgil isn't running here: the page serves netaudio's UI itself."""
    from headhunter import web

    monkeypatch.setattr(web, "virgil_active", lambda: False)


def login(server) -> dict:
    """Headers for a browser logged in to the page: the session cookie and Headhunter's header."""
    from headhunter import auth

    if not getattr(server.engine, "web_password", ""):
        server.engine.web_password = "scrypt$a test password"
    return {"Cookie": f"{auth.COOKIE}={server.sessions.create(server.engine.web_password)}", auth.HEADER: "1"}
