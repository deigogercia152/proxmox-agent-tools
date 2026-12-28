import asyncio
import copy
import json

import httpx
import pytest
from mcp import Client

from app.config import Settings
from app.runner import RunnerClient
from app.server import build_server
from app.tokens import TokenStore

API_KEY = "m" * 40
RUNNER_KEY = "runner-write-key-never-shown"


class FakeRunner:
    """The runner behind an httpx MockTransport: canned responses, every request recorded."""

    def __init__(self):
        self.responses: dict[tuple[str, str], tuple[int, object]] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.auth: list[str | None] = []
        self.hook = None  # optional callable(method, path, body) run before answering

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        self.auth.append(request.headers.get("authorization"))
        if self.hook:
            self.hook(request.method, request.url.path, body)
        status, payload = self.responses.get((request.method, request.url.path), (200, {}))
        return httpx.Response(status, json=copy.deepcopy(payload))

    def requests(self):
        return [c[:2] for c in self.calls]

    def bodies(self, method, path):
        return [c[2] for c in self.calls if c[:2] == (method, path)]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Harness:
    def __init__(self, **settings):
        self.runner = FakeRunner()
        self.clock = Clock()
        self.settings = Settings(
            api_key=API_KEY,
            runner_url="http://runner:8001",
            runner_api_key=RUNNER_KEY,
            plan_poll_seconds=0,
            **settings,
        )
        self.tokens = TokenStore(clock=self.clock)
        runner = RunnerClient(self.settings, transport=httpx.MockTransport(self.runner.handler))
        self.server = build_server(self.settings, runner, self.tokens)

    def call(self, tool: str, **arguments):
        async def go():
            async with Client(self.server) as client:
                result = await client.call_tool(tool, arguments)
                return result.content[0].text

        text = asyncio.run(go())
        return json.loads(text)

    def tool_names(self):
        async def go():
            async with Client(self.server) as client:
                return (await client.list_tools()).tools

        return asyncio.run(go())


@pytest.fixture
def h():
    return Harness()
