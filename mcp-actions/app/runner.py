from typing import Any

import httpx

from app.config import Settings


class RunnerClient:
    """The only way the tools reach the runner. Holds the write key; nothing returns it."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self._settings = settings
        self._transport = transport

    async def call(
        self, method: str, path: str, body: dict | None = None, timeout_seconds: float | None = None
    ) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self._settings.runner_api_key}"}
        timeout = timeout_seconds or self._settings.timeout_seconds
        url = self._settings.runner_url.rstrip("/") + path
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=timeout) as client:
                resp = await client.request(method, url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            return 502, {"detail": f"Runner unreachable ({type(exc).__name__})."}
        try:
            payload = resp.json()
        except ValueError:
            payload = {"detail": resp.text}
        return resp.status_code, payload
