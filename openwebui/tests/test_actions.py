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


def test_long_guideline_diff_is_cut_in_the_dialog_and_attached_in_full(tools):
    diff = "\n".join(f"+line {i}" for i in range(300)) + "\n-old line"
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/docker.md", "needs_diff_confirmation": True, "diff": diff})
    dialog, emitter = Dialog(True), Emitter()
    run(tools.create_doc_note("buenas-practicas/docker.md", "x", __chat_id__="c1", __event_call__=dialog, __event_emitter__=emitter))
    message = dialog.prompts[0]["data"]["message"]
    assert len(message) <= 3000 and message.count("\n") <= 40
    assert "+line 0" in message and "+line 299" not in message
    assert "+300 / -1" in message
    sources = [e["data"] for e in emitter.events if e["type"] == "citation"]
    assert sources[0]["document"] == [f"```diff\n{diff}\n```"]
    assert "buenas-practicas/docker.md" in sources[0]["source"]["name"]
    assert ("POST", "/docs/notes") in [c[:2] for c in tools.calls]


def test_single_huge_diff_line_is_cut_and_attached(tools):
    diff = "+" + "x" * 5000
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/a.canvas", "needs_diff_confirmation": True, "diff": diff})
    dialog, emitter = Dialog(True), Emitter()
    run(tools.create_doc_note("buenas-practicas/a.canvas", "x", __chat_id__="c1", __event_call__=dialog, __event_emitter__=emitter))
    message = dialog.prompts[0]["data"]["message"]
    assert len(message) <= 3000 and "+xxx" in message
    assert [e["type"] for e in emitter.events] == ["citation"]


def test_short_guideline_diff_is_shown_whole_without_attachment(tools):
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/x.md", "needs_diff_confirmation": True, "diff": "+a\n-b"})
    dialog, emitter = Dialog(True), Emitter()
    run(tools.create_doc_note("buenas-practicas/x.md", "x", __chat_id__="c1", __event_call__=dialog, __event_emitter__=emitter))
    assert dialog.prompts[0]["data"]["message"] == "```diff\n+a\n-b\n```"
    assert emitter.events == []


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


CHECKED = {
    "id": "a" * 16,
    "title": "Deploy",
    "hash": "h" * 64,
    "status": "checked",
    "dialog": "**Deploy**\n- [changed] media: compose\n```diff\n+image: vw\n```",
    "confirm": "**Deploy**\nPlan hash: `hhhh`\nChanges: 1",
    "check": {"tasks": []},
}
PID = "a" * 16


class Emitter:
    """Fake __event_emitter__: records every event."""

    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)


def test_propose_attaches_the_full_report_and_applies_nothing(tools):
    tools.responses[("POST", "/plans")] = (200, CHECKED)
    dialog, emitter = Dialog(True), Emitter()
    result = json.loads(run(tools.propose_plan("Deploy", "- hosts: media", __event_call__=dialog, __event_emitter__=emitter)))
    sources = [e["data"] for e in emitter.events if e["type"] == "citation"]
    assert sources[0]["document"] == [CHECKED["dialog"]]
    assert PID in sources[0]["source"]["name"]
    assert dialog.prompts == []
    assert not any(c[1].endswith(("/approve", "/reject")) for c in tools.calls)
    assert result["status"] == "checked" and result["id"] == PID
    assert "+image: vw" not in json.dumps(result)  # the model never gets the report
    assert "apply_plan" in result["next"]


def test_apply_shows_the_short_confirmation_and_approves_the_exact_hash(tools):
    tools.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    tools.responses[("POST", f"/plans/{PID}/approve")] = (200, {**CHECKED, "status": "applying"})
    dialog = Dialog(True)

    async def applied(method, path, body=None, timeout_seconds=None):
        tools.calls.append((method, path, body))
        if path.endswith("/approve"):
            tools.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": "applied", "apply": {"tasks": []}})
        return tools.responses.get((method, path), (200, {}))

    tools._call = applied
    result = json.loads(run(tools.apply_plan(PID, __event_call__=dialog)))
    assert dialog.prompts[0]["data"]["message"] == CHECKED["confirm"]
    approve = [c for c in tools.calls if c[1].endswith("/approve")][0]
    assert approve[2] == {"hash": "h" * 64}
    assert result["status"] == "applied"


def test_rejected_plan_is_never_approved(tools):
    tools.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    for answer in (False, {"error": "Event call timed out."}):
        tools.calls.clear()
        result = run(tools.apply_plan(PID, __event_call__=Dialog(answer)))
        assert "rejected" in result and "revises" in result
        paths = [c[1] for c in tools.calls]
        assert not any(p.endswith("/approve") for p in paths)
        assert paths[-1].endswith("/reject")


@pytest.mark.parametrize("state", ["applied", "rejected", "applying", "failed"])
def test_only_a_checked_plan_reaches_the_dialog(tools, state):
    tools.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": state})
    dialog = Dialog(True)
    result = json.loads(run(tools.apply_plan(PID, __event_call__=dialog)))
    assert result["ok"] is False and result["status"] == state
    assert dialog.prompts == []
    assert [c[1] for c in tools.calls] == [f"/plans/{PID}"]


def test_get_plan_hides_the_dialog_texts(tools):
    tools.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    result = json.loads(run(tools.get_plan(PID)))
    assert "dialog" not in result and "confirm" not in result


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


def test_create_vm_from_iso_sends_the_same_body_as_before(tools):
    tools.responses[("POST", "/proxmox/vm")] = (200, {"plan": {"vmid": 1002, "name": "win"}})
    run(tools.create_vm("win", "local:iso/win.iso", "local-lvm", "vmbr1", __event_call__=Dialog(True)))
    dry, execute = (c[2] for c in tools.calls)
    assert dry == {
        "name": "win",
        "iso": "local:iso/win.iso",
        "storage": "local-lvm",
        "bridge": "vmbr1",
        "cores": 2,
        "memory_mb": 2048,
        "disk_gb": 16,
        "dry_run": True,
    }
    assert execute["vmid"] == 1002


def test_create_vm_from_template_sends_the_template_fields(tools):
    tools.responses[("POST", "/proxmox/vm")] = (200, {"plan": {"vmid": 1002, "name": "vault"}})
    dialog = Dialog(True)
    run(
        tools.create_vm(
            "vault", storage="local-lvm", bridge="vmbr1", template=9000, ip="192.168.20.30/24",
            gateway="192.168.20.1", __event_call__=dialog,
        )
    )
    dry, execute = (c[2] for c in tools.calls)
    assert dry["template"] == 9000 and dry["iso"] is None
    assert dry["ip"] == "192.168.20.30/24" and dry["gateway"] == "192.168.20.1"
    assert "template 9000" in dialog.prompts[0]["data"]["title"]
    assert execute["vmid"] == 1002 and execute["dry_run"] is False


def test_set_guest_options_sends_only_what_changes_and_keeps_the_path_vmid(tools):
    path = "/proxmox/guests/1003/options"
    tools.responses[("POST", path)] = (200, {"plan": {"vmid": 1003, "changes": {"onboot": [0, 1]}, "delete": []}})
    dialog = Dialog(True)
    run(tools.set_guest_options(1003, onboot=True, delete_nic="net1", __event_call__=dialog))
    dry, execute = (c[2] for c in tools.calls)
    assert dry == {"onboot": True, "delete_nic": "net1", "dry_run": True}
    assert execute == {"onboot": True, "delete_nic": "net1", "dry_run": False}
    assert "onboot" in dialog.prompts[0]["data"]["message"]


def test_set_guest_options_is_not_applied_when_rejected(tools):
    tools.responses[("POST", "/proxmox/guests/1003/options")] = (200, {"plan": {"vmid": 1003}})
    result = run(tools.set_guest_options(1003, detach_iso=True, __event_call__=Dialog(False)))
    assert "rejected" in result
    assert [c[2]["dry_run"] for c in tools.calls] == [True]


def test_power_still_does_not_pin_a_vmid_in_the_body(tools):
    tools.responses[("POST", "/proxmox/guests/1000/power")] = (200, {"plan": {"vmid": 1000}})
    run(tools.power_guest(1000, "start", __event_call__=Dialog(True)))
    assert tools.calls[-1][2] == {"action": "start", "dry_run": False}


def test_enroll_guest_shows_the_fingerprint_and_sends_the_approved_request(tools):
    plan = {"target": "vault", "vmid": 1000, "address": "10.0.0.21", "fingerprint": "SHA256:abc"}
    tools.responses[("POST", "/enroll")] = (200, {"plan": plan})
    dialog = Dialog(True)
    run(tools.enroll_guest("vault", 1000, address="10.0.0.21", groups="vms, docker", __event_call__=dialog))
    dry, execute = (c[2] for c in tools.calls)
    assert dry == {"name": "vault", "vmid": 1000, "address": "10.0.0.21", "groups": ["vms", "docker"], "dry_run": True}
    assert execute == {**dry, "dry_run": False}
    assert "SHA256:abc" in dialog.prompts[0]["data"]["message"]
