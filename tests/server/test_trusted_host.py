import pytest


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "localhost:17921", "127.0.0.1:17921"])
def test_loopback_host_allowed(client, host: str):
    res = client.get("/api/status", headers={"Host": host})
    assert res.status_code == 200


@pytest.mark.parametrize("host", [
    "evil.com",
    "attacker.example:17921",
    "localhost.evil.com",
    "127.0.0.1.attacker.com",
    "0.0.0.0",
    "[::1]:17921",
])
def test_rebinding_host_rejected(client, host: str):
    res = client.get("/api/settings", headers={"Host": host})
    assert res.status_code == 400
    res = client.post("/api/settings", headers={"Host": host}, json={"download_dir": "/tmp/x"})
    assert res.status_code == 400
