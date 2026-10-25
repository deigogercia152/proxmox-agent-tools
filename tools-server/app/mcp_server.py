"""MCP (streamable HTTP) view of the read-only tools, for Claude Code.

The tools are generated from the FastAPI routes themselves (tool name = operation_id) and
each call goes back through those routes in-process, so validation, error mapping and the
bearer guard stay exactly those of the OpenAPI path that Open WebUI uses. From outside, /mcp
sits behind the same TOOLS_API_KEY; the key in the in-process client never leaves the process.
"""

from typing import Any

from fastapi import FastAPI
from fastmcp import FastMCP
from starlette.routing import BaseRoute, Match, NoMatchFound

from .core.security import BearerKeyASGI

MCP_PATH = "/mcp"
# Diagnostics forward to the runner with a 90 s timeout; leave room above it.
_INTERNAL_TIMEOUT_SECONDS = 120


class _ExactPathRoute(BaseRoute):
    """Serves one exact path (no trailing-slash redirect) with an ASGI app, for any method."""

    def __init__(self, path: str, app: Any):
        self.path = path
        self.app = app

    def matches(self, scope: dict) -> tuple[Match, dict]:
        if scope["type"] == "http" and scope["path"] == self.path:
            return Match.FULL, {}
        return Match.NONE, {}

    def url_path_for(self, name: str, /, **path_params: Any):
        raise NoMatchFound(name, path_params)

    async def handle(self, scope: dict, receive: Any, send: Any) -> None:
        await self.app(scope, receive, send)


def mount_mcp(app: FastAPI, api_key: str) -> None:
    """Serve the app's own routes as MCP tools at /mcp, behind the bearer key."""
    mcp = FastMCP.from_fastapi(
        app=app,
        httpx_client_kwargs={
            "headers": {"Authorization": f"Bearer {api_key}"},
            "timeout": _INTERNAL_TIMEOUT_SECONDS,
        },
    )
    mcp_app = mcp.http_app(path=MCP_PATH)
    app.router.routes.append(_ExactPathRoute(MCP_PATH, BearerKeyASGI(mcp_app, api_key)))
    app.router.lifespan_context = mcp_app.lifespan
