"""MCP (streamable HTTP) endpoint generated from the read-only OpenAPI routes."""

import anyio
import httpx2
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from app.main import create_app
from test_api import AUTH, KEY, FakeReader, _settings

BASE = "http://tools-server:8000"


def _run_with_mcp(app, headers, action):
    """Speak MCP to the app in-process, with its lifespan running, and return action(client)."""

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, **kwargs)

    async def main():
        async with app.router.lifespan_context(app):
            transport = StreamableHttpTransport(f"{BASE}/mcp", headers=headers, httpx_client_factory=factory)
            async with Client(transport) as client:
                return await action(client)

    return anyio.run(main)


@pytest.fixture
def app(tmp_path):
    return create_app(_settings(tmp_path), reader=FakeReader())


def test_mcp_lists_the_existing_operation_ids_as_tools(app):
    async def names(client):
        return {tool.name for tool in await client.list_tools()}

    tools = _run_with_mcp(app, AUTH, names)
    assert {"read_note", "read_docs", "list_guests", "get_guest", "logs", "scan_target", "image_tags"} <= tools
    operation_ids = {op["operationId"] for path in app.openapi()["paths"].values() for op in path.values()}
    assert tools <= operation_ids  # nothing but the OpenAPI tools (no /docs, /openapi.json, /mcp)


def test_mcp_tool_returns_the_same_data_as_the_openapi_route(app):
    async def call(client):
        return await client.call_tool("list_guests", {})

    result = _run_with_mcp(app, AUTH, call)
    rest = TestClient(app).get("/tools/list_guests", headers=AUTH).json()
    assert result.structured_content == rest


def test_mcp_read_note_returns_the_note_content(app):
    async def call(client):
        return await client.call_tool("read_note", {"note": "documentacion/nginx.md"})

    result = _run_with_mcp(app, AUTH, call)
    assert "nginx runs on 101" in result.content[0].text


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": KEY}])
def test_mcp_without_the_bearer_key_is_refused(app, headers):
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
    with TestClient(app) as client:
        resp = client.post(
            "/mcp", json=init, headers={**headers, "Accept": "application/json, text/event-stream"}
        )
    assert resp.status_code == 401
