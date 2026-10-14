import hmac
from collections.abc import Callable

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

_bearer = HTTPBearer(auto_error=False)


def bearer_key_guard(expected: str) -> Callable[..., None]:
    """Dependency that rejects requests without the expected bearer key."""

    def require_key(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
        if creds is None or not hmac.compare_digest(creds.credentials, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing API key")

    return require_key
