"""Install or update the Infra-Brain native tool in Open WebUI from this repository.

Runs once on every `docker compose up` (service tool-sync), so the tool in Open WebUI
always matches the deployed runner and nobody pastes code by hand. Standard library only.

Environment:
  OPEN_WEBUI_URL         default http://open-webui:8080
  OPEN_WEBUI_ADMIN_KEY   API key of an Open WebUI admin (Settings -> Account -> API keys)
  TOOL_ID                default infra_brain_actions (the id in the tool's URL in Workspace -> Tools)
  TOOL_FILE              default /tool/infra_brain_actions.py
  RUNNER_API_KEY         optional; set as the runner_api_key valve only when the tool is created
  WAIT_SECONDS           default 180; how long to wait for Open WebUI to come up
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

Request = Callable[[str, str, Any], tuple[int, Any]]
TOOLS = "/api/v1/tools"


def parse_meta(source: str) -> dict[str, str]:
    """Read `title:` and `description:` from the tool's frontmatter docstring."""
    match = re.match(r'\s*"""(.*?)"""', source, re.DOTALL)
    meta = {}
    for line in (match.group(1) if match else "").splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() in ("title", "description"):
            meta[key.strip()] = value.strip()
    return meta


def sync(request: Request, tool_id: str, source: str, runner_api_key: str = "") -> str:
    """Create the tool or update its code. Valves are never overwritten on update."""
    meta = parse_meta(source)
    form = {
        "id": tool_id,
        "name": meta.get("title", tool_id),
        "content": source,
        "meta": {"description": meta.get("description", "")},
    }
    status, tools = request("GET", f"{TOOLS}/", None)
    if status != 200:
        raise RuntimeError(f"Listing tools failed ({status}): {tools}")
    if not any(t.get("id") == tool_id for t in tools):
        status, body = request("POST", f"{TOOLS}/create", form)
        if status != 200:
            raise RuntimeError(f"Creating tool {tool_id} failed ({status}): {body}")
        if runner_api_key:
            status, body = request("POST", f"{TOOLS}/id/{tool_id}/valves/update", {"runner_api_key": runner_api_key})
            if status != 200:
                raise RuntimeError(f"Tool {tool_id} created, but setting its valves failed ({status}): {body}")
            return "created (runner_api_key valve set)"
        return "created (set the runner_api_key valve in Open WebUI)"

    status, current = request("GET", f"{TOOLS}/id/{tool_id}", None)
    if status == 200 and isinstance(current, dict) and current.get("content") == source:
        return "unchanged"
    status, body = request("POST", f"{TOOLS}/id/{tool_id}/update", form)
    if status != 200:
        raise RuntimeError(f"Updating tool {tool_id} failed ({status}): {body}")
    return "updated"


def http(base_url: str, api_key: str) -> Request:
    def request(method: str, path: str, body: Any) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base_url.rstrip("/") + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {api_key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        try:
            return status, json.loads(raw or b"null")
        except json.JSONDecodeError:
            return status, raw.decode(errors="replace")

    return request


def wait_until_up(base_url: str, seconds: int) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            with urllib.request.urlopen(base_url.rstrip("/") + "/health", timeout=5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        if time.monotonic() > deadline:
            raise RuntimeError(f"Open WebUI did not answer at {base_url} within {seconds}s")
        time.sleep(3)


def main() -> int:
    base_url = os.environ.get("OPEN_WEBUI_URL", "http://open-webui:8080")
    api_key = os.environ.get("OPEN_WEBUI_ADMIN_KEY", "")
    tool_id = os.environ.get("TOOL_ID", "infra_brain_actions")
    if not api_key:
        print("tool-sync: OPEN_WEBUI_ADMIN_KEY is not set; the tool was not synced.", file=sys.stderr)
        return 1
    try:
        with open(os.environ.get("TOOL_FILE", "/tool/infra_brain_actions.py"), encoding="utf-8") as f:
            source = f.read()
        wait_until_up(base_url, int(os.environ.get("WAIT_SECONDS", "180")))
        result = sync(http(base_url, api_key), tool_id, source, os.environ.get("RUNNER_API_KEY", ""))
    except (OSError, RuntimeError) as exc:
        print(f"tool-sync: {exc}", file=sys.stderr)
        return 1
    print(f"tool-sync: {tool_id} {result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
