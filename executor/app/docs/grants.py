"""Per-chat permission to write docs, granted by the human in Open WebUI.

Grants live in memory on purpose: restarting the executor revokes every grant.
"""

import threading
import time
from collections.abc import Callable

MAX_HOURS = 24


class GrantStore:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._grants: dict[str, float] = {}
        self._lock = threading.Lock()

    def grant(self, chat_id: str, hours: int) -> float:
        hours = max(1, min(hours, MAX_HOURS))
        expires_at = self._clock() + hours * 3600
        with self._lock:
            self._grants[chat_id] = expires_at
        return expires_at

    def expires_at(self, chat_id: str) -> float | None:
        with self._lock:
            expires_at = self._grants.get(chat_id)
            if expires_at is not None and expires_at <= self._clock():
                del self._grants[chat_id]
                return None
            return expires_at

    def is_active(self, chat_id: str) -> bool:
        return self.expires_at(chat_id) is not None

    def revoke(self, chat_id: str) -> None:
        with self._lock:
            self._grants.pop(chat_id, None)
