import json

import pytest


@pytest.mark.parametrize("origin", [
    "http://localhost",
    "http://127.0.0.1",
    "http://localhost:7921",
    "http://localhost:3000",
    "https://localhost:8443",
    "http://127.0.0.1:17921",
    "http://127.0.0.1:7921",
    "chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef",
    "moz-extension://12345678-1234-1234-1234-123456789abc",
    "extension://custom-extension-id",
])
def test_cors_allowed_origins(client, origin: str):
    res = client.get("/api/status", headers={"Origin": origin})
    assert res.status_code == 200
    allow_origin = res.headers.get("Access-Control-Allow-Origin")
    assert allow_origin == origin


@pytest.mark.parametrize("origin", [
    "https://evil.com",
    "http://malicious.org",
    "http://localhost.evil.com",
    "http://127.0.0.1.attacker.com",
    "https://subdomain.localhost.com",
    "http://localhost:3000.evil.com",
    "http://localhost@evil.com",
    "http://0.0.0.0:7921",
    "http://[::1]:7921",
    "file://",
    "null",
])
def test_cors_disallowed_origins(client, origin: str):
    res = client.get("/api/status", headers={"Origin": origin})
    assert res.status_code == 200
    allow_origin = res.headers.get("Access-Control-Allow-Origin")
    # Disallowed origins must not receive Access-Control-Allow-Origin: * or the origin itself
    assert allow_origin is None or allow_origin != origin
    assert allow_origin != "*"


def test_cors_preflight_options_allowed(client):
    origin = "chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef"
    res = client.options(
        "/api/download",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert res.status_code == 200
    assert res.headers.get("Access-Control-Allow-Origin") == origin


def test_cors_preflight_options_disallowed(client):
    origin = "https://evil.com"
    res = client.options(
        "/api/download",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    allow_origin = res.headers.get("Access-Control-Allow-Origin")
    assert allow_origin is None or allow_origin != origin
    assert allow_origin != "*"


def test_legacy_allowed_origins_setting_is_ignored_and_dropped(client, isolated_env):
    """A saved allowed_origins entry must never widen CORS, and is removed on the next save."""
    settings_file = isolated_env["settings_file"]
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    data["allowed_origins"] = [".*"]
    settings_file.write_text(json.dumps(data), encoding="utf-8")

    res = client.get("/api/status", headers={"Origin": "https://evil.com"})
    assert res.headers.get("Access-Control-Allow-Origin") is None
    assert "allowed_origins" not in client.get("/api/settings").json()["settings"]

    saved = client.post("/api/settings", json={"max_concurrent": 2, "allowed_origins": [".*"]})
    assert saved.status_code == 200
    assert "allowed_origins" not in saved.json()["settings"]
    assert "allowed_origins" not in json.loads(settings_file.read_text(encoding="utf-8"))
