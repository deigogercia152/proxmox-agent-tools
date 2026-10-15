import pytest

from sync import parse_meta, sync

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


def test_meta_comes_from_the_frontmatter():
    assert parse_meta(SOURCE) == {"title": "Infra-Brain Actions", "description": "Human-confirmed writes."}


def test_missing_tool_is_created_with_its_valve():
    api = FakeOpenWebUI()
    assert sync(api, "infra_brain_actions", SOURCE, "write-key") == "created (runner_api_key valve set)"
    tool = api.tools["infra_brain_actions"]
    assert tool["content"] == SOURCE and tool["name"] == "Infra-Brain Actions"
    assert tool["valves"] == {"runner_api_key": "write-key"}


def test_missing_tool_without_key_asks_to_set_the_valve():
    api = FakeOpenWebUI()
    assert "set the runner_api_key valve" in sync(api, "infra_brain_actions", SOURCE)
    assert api.writes() == ["/api/v1/tools/create"]


def test_existing_tool_gets_the_new_code_and_keeps_its_valves():
    old = {"id": "infra_brain_actions", "content": "old", "valves": {"runner_api_key": "kept"}}
    api = FakeOpenWebUI([old])
    assert sync(api, "infra_brain_actions", SOURCE, "other-key") == "updated"
    assert api.tools["infra_brain_actions"]["content"] == SOURCE
    assert api.tools["infra_brain_actions"]["valves"] == {"runner_api_key": "kept"}
    assert api.writes() == ["/api/v1/tools/id/infra_brain_actions/update"]


def test_same_code_writes_nothing():
    api = FakeOpenWebUI([{"id": "infra_brain_actions", "content": SOURCE}])
    assert sync(api, "infra_brain_actions", SOURCE) == "unchanged"
    assert api.writes() == []


@pytest.mark.parametrize(
    "path",
    ["/api/v1/tools/", "/api/v1/tools/create", "/api/v1/tools/id/infra_brain_actions/valves/update"],
)
def test_api_errors_stop_with_the_status(path):
    api = FakeOpenWebUI(fail={path: 401})
    with pytest.raises(RuntimeError, match="401"):
        sync(api, "infra_brain_actions", SOURCE, "write-key")


def test_update_error_stops_with_the_status():
    api = FakeOpenWebUI([{"id": "infra_brain_actions", "content": "old"}], fail={"/api/v1/tools/id/infra_brain_actions/update": 403})
    with pytest.raises(RuntimeError, match="403"):
        sync(api, "infra_brain_actions", SOURCE)
