import hmac
import json
from collections.abc import Callable
from typing import Any

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

_bearer = HTTPBearer(auto_error=False)
_DETAIL = "Invalid or missing API key"


def key_matches(presented: str | None, expected: str) -> bool:
    """Constant-time comparison of a presented bearer key with the expected one."""
    return presented is not None and hmac.compare_digest(presented.encode(), expected.encode())


def bearer_key_guard(expected: str) -> Callable[..., None]:
    """Dependency that rejects requests without the expected bearer key."""

    def require_key(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
        if creds is None or not key_matches(creds.credentials, expected):
            raise HTTPException(status_code=401, detail=_DETAIL)

    return require_key


class BearerKeyASGI:
    """ASGI wrapper applying the same bearer-key check to a mounted ASGI app (the MCP endpoint)."""

    def __init__(self, app: Any, expected: str):
        self._app = app
        self._expected = expected

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] == "http" and not key_matches(_bearer_credentials(scope), self._expected):
            body = json.dumps({"detail": _DETAIL}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self._app(scope, receive, send)


def _bearer_credentials(scope: dict) -> str | None:
    """Credentials of an 'Authorization: Bearer <key>' header, parsed like FastAPI's HTTPBearer."""
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            scheme, _, credentials = value.decode("latin-1").partition(" ")
            return credentials if scheme.lower() == "bearer" and credentials else None
    return None
