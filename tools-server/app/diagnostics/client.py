"""Client for the runner read catalog. The runner holds the SSH keys; this server only
forwards a validated operation name, a target name and parameters."""

from typing import Any, Protocol

import requests


class DiagnosticsError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


class Diagnostics(Protocol):
    def describe(self) -> dict[str, Any]: ...
    def run(self, target: str, operation: str, args: dict[str, Any]) -> dict[str, Any]: ...


class RunnerDiagnostics:
    def __init__(self, url: str, key: str, timeout: int = 90):
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {key}"}
        self._timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None) -> dict[str, Any]:
        try:
            resp = requests.request(method, self._url + path, json=body, headers=self._headers, timeout=self._timeout)
        except requests.RequestException as exc:
            raise DiagnosticsError(502, "The runner is not reachable") from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = {"detail": resp.text[:500]}
        if resp.status_code >= 400:
            raise DiagnosticsError(resp.status_code, payload.get("detail", payload))
        return payload

    def describe(self) -> dict[str, Any]:
        return self._call("GET", "/catalog")

    def run(self, target: str, operation: str, args: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", "/catalog/run", {"target": target, "operation": operation, "args": args})
