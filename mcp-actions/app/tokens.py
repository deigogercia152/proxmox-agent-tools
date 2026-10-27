"""Single-use preview tokens: an execute call runs only the request a preview showed."""

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


def canonical(action: str, path: str, body: dict) -> str:
    """The normalized request a token is bound to."""
    return json.dumps({"action": action, "path": path, "body": body}, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Preview:
    request: str
    result: Any  # what the runner previewed (plan or diff); a fresh dry run must still match it
    expires_at: float
    # What the execute call may omit and take from here instead (e.g. the content of a note).
    payload: Any = None


class TokenStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic, ttl_seconds: float = 15 * 60):
        self._clock = clock
        self._ttl = ttl_seconds
        self._previews: dict[str, Preview] = {}

    @property
    def ttl_seconds(self) -> float:
        return self._ttl

    def issue(self, request: str, result: Any, payload: Any = None, prefix: str = "") -> str:
        """A new token. `prefix` is a server-side verdict others may read (e.g. a hook): since only
        issued tokens are accepted, a prefix cannot be forged onto a token."""
        self._purge()
        token = prefix + secrets.token_urlsafe(24)
        self._previews[token] = Preview(request, result, self._clock() + self._ttl, payload)
        return token

    def payload(self, token: str) -> Any:
        """The stored payload of an unexpired token, without using it up."""
        preview = self._previews.get(token) if token else None
        if preview is None or self._clock() > preview.expires_at:
            return None
        return preview.payload

    def consume(self, token: str, request: str) -> tuple[Preview | None, str]:
        """Burn the token and return its preview, or (None, why it is refused).

        A token is burned on any use, even a refused one: a wrong attempt needs a new preview.
        """
        preview = self._previews.pop(token, None) if token else None
        if preview is None:
            return None, "Unknown or already used token. Call the preview tool again and show its result to the user."
        if self._clock() > preview.expires_at:
            return None, "The token expired. Call the preview tool again and show its result to the user."
        if not secrets.compare_digest(preview.request, request):
            return None, "The token was issued for different arguments. Call the preview tool again with these arguments."
        return preview, ""

    def _purge(self) -> None:
        now = self._clock()
        for token in [t for t, p in self._previews.items() if now > p.expires_at]:
            del self._previews[token]
