"""HTTP surface: bearer on /mcp and the startup key check."""

import pytest
from starlette.testclient import TestClient

from app.main import create_app
from conftest import API_KEY

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("MCP_ACTIONS_API_KEY", API_KEY)
    monkeypatch.setenv("RUNNER_API_KEY", "r")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "testserver")
    return monkeypatch


@pytest.mark.parametrize("auth", [None, "Bearer wrong", f"Basic {API_KEY}", f"Bearer {API_KEY}x"])
def test_mcp_without_the_right_bearer_is_refused(env, auth):
    headers = dict(HEADERS)
    if auth:
        headers["Authorization"] = auth
    with TestClient(create_app()) as client:
        assert client.post("/mcp", json=INIT, headers=headers).status_code == 401


def test_mcp_with_the_right_bearer_answers(env):
    with TestClient(create_app()) as client:
        resp = client.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": f"Bearer {API_KEY}"})
    assert resp.status_code == 200
    assert "result" in resp.json()


@pytest.mark.parametrize("key", ["", "short"])
def test_startup_refuses_a_short_api_key(env, key):
    env.setenv("MCP_ACTIONS_API_KEY", key)
    with pytest.raises(RuntimeError):
        create_app()



def test_settings_accept_a_fractional_poll_interval(env):
    from app.config import load_settings

    env.setenv("PLAN_POLL_SECONDS", "0.5")
    assert load_settings().plan_poll_seconds == 0.5
