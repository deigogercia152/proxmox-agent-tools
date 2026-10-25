import hmac
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount

from app.config import Settings, load_settings
from app.runner import RunnerClient
from app.server import build_server
from app.tokens import TokenStore

ASGIApp = Callable[[dict, Callable, Callable], Awaitable[None]]


def bearer_guard(app: ASGIApp, expected: str) -> ASGIApp:
    """Reject every HTTP request that does not carry the expected bearer key."""
    wanted = f"Bearer {expected}".encode()

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(given, wanted):
                await JSONResponse({"detail": "Invalid or missing API key"}, status_code=401)(scope, receive, send)
                return
        await app(scope, receive, send)

    return guarded


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or load_settings()
    server = build_server(settings, RunnerClient(settings), TokenStore())
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(settings.allowed_hosts),
        allowed_hosts=list(settings.allowed_hosts),
    )
    # Stateless JSON: every call is one POST; the preview tokens live in this process, not in a session.
    mcp_app = server.streamable_http_app(json_response=True, stateless_http=True, transport_security=security)

    @asynccontextmanager
    async def lifespan(_app):
        async with server.session_manager.run():
            yield

    return Starlette(routes=[Mount("/", app=bearer_guard(mcp_app, settings.api_key))], lifespan=lifespan)
