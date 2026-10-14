import asyncio
import json

import pytest

from infra_brain_actions import Tools, _confirm


def run(coro):
    return asyncio.run(coro)


class Dialog:
    """Fake __event_call__: records prompts and answers with a fixed value."""

    def __init__(self, answer):
        self.answer = answer
        self.prompts = []

    async def __call__(self, event):
        self.prompts.append(event)
        return self.answer


@pytest.fixture
def tools(monkeypatch):
    tool = Tools()
    tool.valves.plan_poll_seconds = 1
    tool.calls = []
    tool.responses = {}

    async def fake_call(method, path, body=None, timeout_seconds=None):
        tool.calls.append((method, path, body))
        return tool.responses.get((method, path), (200, {}))

    monkeypatch.setattr(tool, "_call", fake_call)
    return tool


@pytest.mark.parametrize("answer", [False, None, {"error": "Event call timed out."}, "yes", 1])
def test_confirm_only_accepts_explicit_true(answer):
    assert run(_confirm(Dialog(answer), "t", "m")) is False


def test_confirm_without_browser_is_refusal():
    assert run(_confirm(None, "t", "m")) is False
    assert run(_confirm(Dialog(True), "t", "m")) is True


def test_proxmox_action_shows_runner_plan_and_runs_after_ok(tools):
    tools.responses[("POST", "/proxmox/guests/1000/power")] = (200, {"plan": {"vmid": 1000, "name": "dns"}})
    dialog = Dialog(True)
    run(tools.power_guest(1000, "reboot", __event_call__=dialog))
    assert "name: dns" in dialog.prompts[0]["data"]["message"]
    assert [c[2]["dry_run"] for c in tools.calls] == [True, False]


def test_proxmox_action_is_not_executed_when_rejected_or_timed_out(tools):
    tools.responses[("POST", "/proxmox/lxc")] = (200, {"plan": {"hostname": "x"}})
    for answer in (False, {"error": "Client session disconnected."}):
        tools.calls.clear()
        result = run(tools.create_lxc("x", "t", "s", "b", __event_call__=Dialog(answer)))
        assert "rejected" in result
        assert [c[2]["dry_run"] for c in tools.calls] == [True]


def test_proxmox_policy_errors_skip_the_dialog(tools):
    tools.responses[("POST", "/proxmox/lxc")] = (422, {"detail": "bridge must be one of ['vmbr1']"})
    dialog = Dialog(True)
    result = json.loads(run(tools.create_lxc("x", "t", "s", "vmbr0", __event_call__=dialog)))
    assert result["ok"] is False
    assert dialog.prompts == []


PREVIEW = ("POST", "/docs/preview")


def test_doc_write_asks_once_per_chat_then_writes(tools):
    tools.responses[("GET", "/docs/grants/c1")] = (200, {"expires_at": None})
    dialog = Dialog(True)
    run(tools.create_doc_note("documentacion/a.md", "x", __chat_id__="c1", __event_call__=dialog))
    assert len(dialog.prompts) == 1
    assert [c[:2] for c in tools.calls] == [
        PREVIEW,
        ("GET", "/docs/grants/c1"),
        ("POST", "/docs/grants"),
        ("POST", "/docs/notes"),
    ]
    assert "confirmed" not in tools.calls[-1][2]

    tools.calls.clear()
    tools.responses[("GET", "/docs/grants/c1")] = (200, {"expires_at": 123.0})
    run(tools.update_doc_note("documentacion/a.md", "y", "0" * 64, __chat_id__="c1", __event_call__=dialog))
    assert len(dialog.prompts) == 1
    assert [c[:2] for c in tools.calls] == [PREVIEW, ("GET", "/docs/grants/c1"), ("PUT", "/docs/notes")]


def test_guideline_write_shows_the_runner_diff_every_time(tools):
    tools.responses[PREVIEW] = (
        200,
        {"file": "buenas-practicas/docker.md", "needs_diff_confirmation": True, "diff": "+use pinned tags"},
    )
    dialog = Dialog(True)
    for _ in range(2):
        run(tools.create_doc_note("buenas-practicas/docker.md", "x", __chat_id__="c1", __event_call__=dialog))
    assert len(dialog.prompts) == 2
    assert "+use pinned tags" in dialog.prompts[0]["data"]["message"]
    writes = [c for c in tools.calls if c[:2] == ("POST", "/docs/notes")]
    assert all(c[2]["confirmed"] is True for c in writes)
    assert ("GET", "/docs/grants/c1") not in [c[:2] for c in tools.calls]


def test_rejected_guideline_diff_is_not_written(tools):
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/x.md", "needs_diff_confirmation": True, "diff": "+x"})
    result = run(tools.create_doc_note("buenas-practicas/x.md", "x", __chat_id__="c1", __event_call__=Dialog(False)))
    assert "rejected" in result
    assert ("POST", "/docs/notes") not in [c[:2] for c in tools.calls]


def test_invalid_path_is_reported_without_dialog(tools):
    tools.responses[PREVIEW] = (422, {"detail": "It must start with one of: documentacion/, buenas-practicas/"})
    dialog = Dialog(True)
    result = json.loads(run(tools.create_doc_note("a.md", "x", __chat_id__="c1", __event_call__=dialog)))
    assert result["ok"] is False and "documentacion/" in result["error"]
    assert dialog.prompts == []


def test_doc_write_refused_without_permission_or_chat(tools):
    tools.responses[("GET", "/docs/grants/c1")] = (200, {"expires_at": None})
    result = run(tools.create_doc_note("documentacion/a.md", "x", __chat_id__="c1", __event_call__=Dialog(False)))
    assert "did not allow" in result
    assert ("POST", "/docs/notes") not in [c[:2] for c in tools.calls]
    assert "inside a chat" in run(tools.create_doc_note("a.md", "x", __chat_id__=None))


def test_create_executes_the_vmid_shown_in_the_dialog(tools):
    tools.responses[("POST", "/proxmox/lxc")] = (200, {"plan": {"vmid": 1002, "hostname": "x"}})
    run(tools.create_lxc("x", "t", "s", "b", __event_call__=Dialog(True)))
    dry, execute = (c[2] for c in tools.calls)
    assert "vmid" not in dry
    assert execute["vmid"] == 1002
    assert execute["dry_run"] is False


CHECKED = {"id": "a" * 16, "hash": "h" * 64, "status": "checked", "dialog": "**Deploy**\n- [changed] media: compose", "check": {"tasks": []}}


def test_plan_dialog_shows_the_runner_report_and_approves_the_exact_hash(tools):
    tools.responses[("POST", "/plans")] = (200, CHECKED)
    tools.responses[("POST", f"/plans/{'a' * 16}/approve")] = (200, {**CHECKED, "status": "applying"})
    tools.responses[("GET", f"/plans/{'a' * 16}")] = (200, {**CHECKED, "status": "applied", "apply": {"tasks": []}})
    dialog = Dialog(True)
    result = json.loads(run(tools.propose_plan("Deploy", "- hosts: media", __event_call__=dialog)))
    assert dialog.prompts[0]["data"]["message"] == CHECKED["dialog"]
    approve = [c for c in tools.calls if c[1].endswith("/approve")][0]
    assert approve[2] == {"hash": "h" * 64}
    assert result["status"] == "applied"


def test_rejected_plan_is_never_approved(tools):
    tools.responses[("POST", "/plans")] = (200, CHECKED)
    for answer in (False, {"error": "Event call timed out."}):
        tools.calls.clear()
        result = run(tools.propose_plan("Deploy", "- hosts: media", __event_call__=Dialog(answer)))
        assert "rejected" in result and "revises" in result
        paths = [c[1] for c in tools.calls]
        assert not any(p.endswith("/approve") for p in paths)
        assert paths[-1].endswith("/reject")


def test_plan_refused_by_the_filter_skips_the_dialog(tools):
    tools.responses[("POST", "/plans")] = (422, {"detail": {"errors": ["lookups run on the runner"]}})
    dialog = Dialog(True)
    result = json.loads(run(tools.propose_plan("x", "- hosts: media", __event_call__=dialog)))
    assert result["ok"] is False and dialog.prompts == []


def test_plan_files_must_be_json(tools):
    result = json.loads(run(tools.propose_plan("x", "- hosts: media", files_json="not json")))
    assert result["ok"] is False
    assert tools.calls == []


def test_rollback_needs_confirmation_of_the_runner_snapshot_list(tools):
    pid = "b" * 16
    tools.responses[("GET", f"/plans/{pid}/rollback")] = (200, {"hash": "h" * 64, "dialog": "- media -> snapshot `ib-x`"})
    tools.responses[("POST", f"/plans/{pid}/rollback")] = (200, {"status": "rolled_back", "rollback": []})
    assert "rejected" in run(tools.rollback_plan(pid, __event_call__=Dialog(False)))
    assert ("POST", f"/plans/{pid}/rollback") not in [c[:2] for c in tools.calls]
    dialog = Dialog(True)
    result = json.loads(run(tools.rollback_plan(pid, __event_call__=dialog)))
    assert "ib-x" in dialog.prompts[0]["data"]["message"]
    assert result["ok"] is True
    assert tools.calls[-1][2] == {"hash": "h" * 64}
