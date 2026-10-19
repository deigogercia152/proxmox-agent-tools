import pytest

from sync import parse_meta, sync

TOOL = "infra_brain_actions"
SOURCE = '"""\ntitle: Infra-Brain Actions\ndescription: Human-confirmed writes.\nversion: 2.1.0\n"""\n\nclass Tools: ...\n'


class FakeOpenWebUI:
    """Records requests and answers like the Open WebUI tools API."""

    def __init__(self, tools=None, fail=None):
        self.tools = {t["id"]: t for t in (tools or [])}
        self.fail = fail or {}
        self.calls = []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if path in self.fail:
            return self.fail[path], {"detail": "boom"}
        if method == "GET" and path == "/api/v1/tools/":
            return 200, list(self.tools.values())
        if method == "GET":
            return 200, self.tools[path.rsplit("/", 1)[1]]
        if path.endswith("/create"):
            self.tools[body["id"]] = {**body, "valves": {}}
        elif path.endswith("/valves/update"):
            self.tools[path.split("/")[-3]]["valves"].update(body)
        elif path.endswith("/update"):
            self.tools[body["id"]].update(body)
        return 200, {}

    def writes(self):
        return [c[1] for c in self.calls if c[0] == "POST"]


def test_name_and_description_come_from_the_frontmatter():
    meta = parse_meta(SOURCE)
    assert meta["title"] == "Infra-Brain Actions"
    assert meta["description"] == "Human-confirmed writes."


def test_missing_tool_is_created_with_the_runner_key_valve():
    api = FakeOpenWebUI()
    assert sync(api, TOOL, SOURCE, "write-key").startswith("created")
    tool = api.tools[TOOL]
    assert tool["content"] == SOURCE and tool["name"] == "Infra-Brain Actions"
    assert tool["valves"] == {"runner_api_key": "write-key"}


def test_missing_tool_without_key_is_created_and_asks_for_the_valve():
    api = FakeOpenWebUI()
    assert "runner_api_key" in sync(api, TOOL, SOURCE)
    assert api.tools[TOOL]["valves"] == {}
    assert not any(p.endswith("/valves/update") for p in api.writes())


def test_existing_tool_gets_the_new_code_and_keeps_its_valves():
    api = FakeOpenWebUI([{"id": TOOL, "content": "old", "valves": {"runner_api_key": "kept"}}])
    assert sync(api, TOOL, SOURCE, "other-key") == "updated"
    assert api.tools[TOOL]["content"] == SOURCE
    assert api.tools[TOOL]["valves"] == {"runner_api_key": "kept"}
    assert not any(p.endswith("/valves/update") for p in api.writes())


def test_same_code_writes_nothing():
    api = FakeOpenWebUI([{"id": TOOL, "content": SOURCE}])
    assert sync(api, TOOL, SOURCE) == "unchanged"
    assert api.writes() == []


@pytest.mark.parametrize(
    ("existing", "path", "status"),
    [
        ([], "/api/v1/tools/", 401),
        ([], "/api/v1/tools/create", 401),
        ([], f"/api/v1/tools/id/{TOOL}/valves/update", 401),
        ([{"id": TOOL, "content": "old"}], f"/api/v1/tools/id/{TOOL}/update", 403),
    ],
)
def test_api_errors_stop_the_sync_with_the_status(existing, path, status):
    api = FakeOpenWebUI(existing, fail={path: status})
    with pytest.raises(RuntimeError, match=str(status)):
        sync(api, TOOL, SOURCE, "write-key")
