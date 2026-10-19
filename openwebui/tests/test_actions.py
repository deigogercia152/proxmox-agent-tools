import asyncio
import copy
import json

import pytest

from infra_brain_actions import Tools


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

    def message(self, index=0):
        return self.prompts[index]["data"]["message"]


class Emitter:
    """Fake __event_emitter__: records every event."""

    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)

    def citations(self):
        return [e["data"] for e in self.events if e["type"] == "citation"]


@pytest.fixture
def tools(monkeypatch):
    tool = Tools()
    tool.valves.plan_poll_seconds = 1
    tool.calls = []
    tool.responses = {}

    async def fake_call(method, path, body=None, timeout_seconds=None):
        tool.calls.append((method, path, body))
        # A fresh copy per call, like a real HTTP response: the tool may mutate what it gets.
        return copy.deepcopy(tool.responses.get((method, path), (200, {})))

    monkeypatch.setattr(tool, "_call", fake_call)
    return tool


def requests(tools):
    return [c[:2] for c in tools.calls]


# --- Proxmox actions: runner dry run, human OK, then exactly the approved plan -----------

# __event_call__ returns {"error": ...} on timeout or disconnect: truthy, but not an approval.
NOT_APPROVED = [False, None, {"error": "Event call timed out."}, "yes", 1]


@pytest.mark.parametrize("answer", NOT_APPROVED)
def test_proxmox_action_runs_only_after_an_explicit_true(tools, answer):
    tools.responses[("POST", "/proxmox/lxc")] = (200, {"plan": {"hostname": "x"}})
    run(tools.create_lxc("x", "t", "s", "b", __event_call__=Dialog(answer)))
    assert [c[2]["dry_run"] for c in tools.calls] == [True]


def test_proxmox_action_without_a_browser_is_not_executed(tools):
    tools.responses[("POST", "/proxmox/guests/1000/power")] = (200, {"plan": {"vmid": 1000}})
    run(tools.power_guest(1000, "reboot", __event_call__=None))
    assert [c[2]["dry_run"] for c in tools.calls] == [True]


def test_proxmox_action_shows_the_runner_plan_then_executes_after_ok(tools):
    tools.responses[("POST", "/proxmox/guests/1000/power")] = (200, {"plan": {"vmid": 1000, "name": "dns"}})
    dialog = Dialog(True)
    run(tools.power_guest(1000, "reboot", __event_call__=dialog))
    assert "dns" in dialog.message()
    assert [c[2]["dry_run"] for c in tools.calls] == [True, False]


def test_proxmox_policy_errors_skip_the_dialog(tools):
    tools.responses[("POST", "/proxmox/lxc")] = (422, {"detail": "bridge must be one of ['vmbr1']"})
    dialog = Dialog(True)
    result = json.loads(run(tools.create_lxc("x", "t", "s", "vmbr0", __event_call__=dialog)))
    assert result["ok"] is False
    assert dialog.prompts == []
    assert len(tools.calls) == 1


def test_create_executes_the_vmid_shown_in_the_dialog(tools):
    tools.responses[("POST", "/proxmox/lxc")] = (200, {"plan": {"vmid": 1002, "hostname": "x"}})
    run(tools.create_lxc("x", "t", "s", "b", __event_call__=Dialog(True)))
    dry, execute = (c[2] for c in tools.calls)
    assert "vmid" not in dry
    assert execute == {**dry, "vmid": 1002, "dry_run": False}


def test_guest_actions_keep_the_vmid_in_the_path_not_the_body(tools):
    tools.responses[("POST", "/proxmox/guests/1000/power")] = (200, {"plan": {"vmid": 1000}})
    run(tools.power_guest(1000, "start", __event_call__=Dialog(True)))
    execute = tools.calls[-1][2]
    assert "vmid" not in execute
    assert execute["action"] == "start" and execute["dry_run"] is False


def test_create_vm_from_iso_sends_no_template_fields(tools):
    tools.responses[("POST", "/proxmox/vm")] = (200, {"plan": {"vmid": 1002, "name": "win"}})
    run(tools.create_vm("win", "local:iso/win.iso", "local-lvm", "vmbr1", __event_call__=Dialog(True)))
    dry, execute = (c[2] for c in tools.calls)
    assert dry["iso"] == "local:iso/win.iso"
    assert not {"template", "ip", "gateway"} & dry.keys()
    assert execute["vmid"] == 1002


def test_create_vm_from_template_sends_the_template_fields_and_names_it_in_the_dialog(tools):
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
    assert "9000" in dialog.prompts[0]["data"]["title"]
    assert execute["vmid"] == 1002 and execute["dry_run"] is False


def test_set_guest_options_sends_only_what_changes(tools):
    tools.responses[("POST", "/proxmox/guests/1003/options")] = (200, {"plan": {"vmid": 1003, "changes": {"onboot": [0, 1]}}})
    run(tools.set_guest_options(1003, onboot=True, delete_nic="net1", __event_call__=Dialog(True)))
    dry, execute = (c[2] for c in tools.calls)
    assert dry == {"onboot": True, "delete_nic": "net1", "dry_run": True}
    assert execute == {**dry, "dry_run": False}


def test_enroll_guest_shows_the_fingerprint_and_executes_the_approved_request(tools):
    plan = {"target": "vault", "vmid": 1000, "address": "10.0.0.21", "fingerprint": "SHA256:abc"}
    tools.responses[("POST", "/enroll")] = (200, {"plan": plan})
    dialog = Dialog(True)
    run(tools.enroll_guest("vault", 1000, address="10.0.0.21", groups="vms, docker", __event_call__=dialog))
    dry, execute = (c[2] for c in tools.calls)
    assert dry["groups"] == ["vms", "docker"]
    assert execute == {**dry, "dry_run": False}
    assert "SHA256:abc" in dialog.message()


# --- Doc notes: one grant per chat for docs, a diff approval for every guideline change ---

PREVIEW = ("POST", "/docs/preview")


def test_doc_write_asks_once_per_chat_then_writes(tools):
    tools.responses[("GET", "/docs/grants/c1")] = (200, {"expires_at": None})
    dialog = Dialog(True)
    run(tools.create_doc_note("documentacion/a.md", "x", __chat_id__="c1", __event_call__=dialog))
    assert len(dialog.prompts) == 1
    assert ("POST", "/docs/grants") in requests(tools)
    write = next(c for c in tools.calls if c[:2] == ("POST", "/docs/notes"))
    assert "confirmed" not in write[2]

    tools.calls.clear()
    tools.responses[("GET", "/docs/grants/c1")] = (200, {"expires_at": 123.0})
    run(tools.update_doc_note("documentacion/a.md", "y", "0" * 64, __chat_id__="c1", __event_call__=dialog))
    assert len(dialog.prompts) == 1
    assert ("PUT", "/docs/notes") in requests(tools)
    assert ("POST", "/docs/grants") not in requests(tools)


def test_doc_write_is_not_done_when_the_user_refuses_the_grant(tools):
    tools.responses[("GET", "/docs/grants/c1")] = (200, {"expires_at": None})
    run(tools.create_doc_note("documentacion/a.md", "x", __chat_id__="c1", __event_call__=Dialog(False)))
    assert ("POST", "/docs/grants") not in requests(tools)
    assert ("POST", "/docs/notes") not in requests(tools)


def test_doc_write_outside_a_chat_calls_nothing(tools):
    run(tools.create_doc_note("documentacion/a.md", "x", __chat_id__=None, __event_call__=Dialog(True)))
    assert tools.calls == []


def test_invalid_path_is_reported_without_dialog_or_write(tools):
    tools.responses[PREVIEW] = (422, {"detail": "It must start with one of: documentacion/, buenas-practicas/"})
    dialog = Dialog(True)
    result = json.loads(run(tools.create_doc_note("a.md", "x", __chat_id__="c1", __event_call__=dialog)))
    assert result["ok"] is False
    assert dialog.prompts == []
    assert requests(tools) == [PREVIEW]


def test_guideline_write_shows_the_runner_diff_every_time(tools):
    tools.responses[PREVIEW] = (
        200,
        {"file": "buenas-practicas/docker.md", "needs_diff_confirmation": True, "diff": "+use pinned tags"},
    )
    dialog = Dialog(True)
    for _ in range(2):
        run(tools.create_doc_note("buenas-practicas/docker.md", "x", __chat_id__="c1", __event_call__=dialog))
    assert len(dialog.prompts) == 2
    assert "+use pinned tags" in dialog.message()
    writes = [c for c in tools.calls if c[:2] == ("POST", "/docs/notes")]
    assert len(writes) == 2 and all(c[2]["confirmed"] is True for c in writes)
    assert ("GET", "/docs/grants/c1") not in requests(tools)  # a chat grant never covers guidelines


def test_rejected_guideline_diff_is_not_written(tools):
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/x.md", "needs_diff_confirmation": True, "diff": "+x"})
    run(tools.create_doc_note("buenas-practicas/x.md", "x", __chat_id__="c1", __event_call__=Dialog(False)))
    assert ("POST", "/docs/notes") not in requests(tools)


@pytest.mark.parametrize(
    ("diff", "shown"),
    [
        ("\n".join(f"+line {i}" for i in range(300)) + "\n-old line", "+line 0"),  # too many lines
        ("+" + "x" * 5000, "+xxx"),  # one huge line, e.g. single-line canvas JSON
    ],
)
def test_long_guideline_diff_is_cut_to_fit_the_dialog_and_attached_in_full(tools, diff, shown):
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/docker.md", "needs_diff_confirmation": True, "diff": diff})
    dialog, emitter = Dialog(True), Emitter()
    run(tools.create_doc_note("buenas-practicas/docker.md", "x", __chat_id__="c1", __event_call__=dialog, __event_emitter__=emitter))
    message = dialog.message()
    assert len(message) <= 3000 and message.count("\n") <= 40  # the dialog has no scroll
    assert shown in message and diff not in message
    attached = emitter.citations()
    assert len(attached) == 1 and diff in attached[0]["document"][0]
    assert "buenas-practicas/docker.md" in attached[0]["source"]["name"]
    assert ("POST", "/docs/notes") in requests(tools)


def test_short_guideline_diff_is_shown_whole_without_attachment(tools):
    tools.responses[PREVIEW] = (200, {"file": "buenas-practicas/x.md", "needs_diff_confirmation": True, "diff": "+a\n-b"})
    dialog, emitter = Dialog(True), Emitter()
    run(tools.create_doc_note("buenas-practicas/x.md", "x", __chat_id__="c1", __event_call__=dialog, __event_emitter__=emitter))
    assert "+a\n-b" in dialog.message()
    assert emitter.citations() == []


# --- Ansible plans: report to the human only, approval bound to the rehearsed hash -------

PID = "a" * 16
CHECKED = {
    "id": PID,
    "title": "Deploy",
    "hash": "h" * 64,
    "status": "checked",
    "dialog": "**Deploy**\n- [changed] media: compose\n```diff\n+image: vw\n```",
    "confirm": "**Deploy**\nPlan hash: `hhhh`\nChanges: 1",
    "check": {"tasks": []},
}


def test_propose_attaches_the_report_for_the_human_and_applies_nothing(tools):
    tools.responses[("POST", "/plans")] = (200, CHECKED)
    dialog, emitter = Dialog(True), Emitter()
    result = json.loads(run(tools.propose_plan("Deploy", "- hosts: media", __event_call__=dialog, __event_emitter__=emitter)))
    attached = emitter.citations()
    assert attached[0]["document"] == [CHECKED["dialog"]]
    assert PID in attached[0]["source"]["name"]
    assert dialog.prompts == []
    assert not any(c[1].endswith(("/approve", "/reject")) for c in tools.calls)
    assert result["status"] == "checked" and result["id"] == PID
    assert "+image: vw" not in json.dumps(result)  # the model never gets the report


def test_plan_refused_by_the_runner_is_reported_as_not_ok(tools):
    tools.responses[("POST", "/plans")] = (422, {"detail": {"errors": ["lookups run on the runner"]}})
    result = json.loads(run(tools.propose_plan("x", "- hosts: media")))
    assert result["ok"] is False and result["status"] == 422


def test_plan_files_must_be_json(tools):
    result = json.loads(run(tools.propose_plan("x", "- hosts: media", files_json="not json")))
    assert result["ok"] is False
    assert tools.calls == []


def test_apply_shows_the_runner_confirmation_and_approves_the_exact_hash(tools):
    tools.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    dialog = Dialog(True)

    async def applied(method, path, body=None, timeout_seconds=None):
        tools.calls.append((method, path, body))
        if path.endswith("/approve"):
            tools.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": "applied", "apply": {"tasks": []}})
        return copy.deepcopy(tools.responses.get((method, path), (200, {})))

    tools._call = applied
    result = json.loads(run(tools.apply_plan(PID, __event_call__=dialog)))
    assert dialog.message() == CHECKED["confirm"]
    approve = next(c for c in tools.calls if c[1].endswith("/approve"))
    assert approve[2] == {"hash": CHECKED["hash"]}
    assert result["status"] == "applied"


@pytest.mark.parametrize("answer", NOT_APPROVED)
def test_unapproved_plan_is_rejected_and_never_approved(tools, answer):
    tools.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    run(tools.apply_plan(PID, __event_call__=Dialog(answer)))
    paths = [c[1] for c in tools.calls]
    assert not any(p.endswith("/approve") for p in paths)
    assert f"/plans/{PID}/reject" in paths


@pytest.mark.parametrize("state", ["applied", "rejected", "applying", "failed"])
def test_only_a_checked_plan_reaches_the_dialog(tools, state):
    tools.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": state})
    dialog = Dialog(True)
    result = json.loads(run(tools.apply_plan(PID, __event_call__=dialog)))
    assert result["ok"] is False and result["status"] == state
    assert dialog.prompts == []
    assert not any(c[1].endswith("/approve") for c in tools.calls)


def test_get_plan_hides_the_dialog_texts_from_the_model(tools):
    tools.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    result = json.loads(run(tools.get_plan(PID)))
    assert "dialog" not in result and "confirm" not in result
    assert "+image: vw" not in json.dumps(result)


def test_rollback_runs_only_after_the_runner_snapshot_list_is_approved(tools):
    pid = "b" * 16
    tools.responses[("GET", f"/plans/{pid}/rollback")] = (200, {"hash": "h" * 64, "dialog": "- media -> snapshot `ib-x`"})
    tools.responses[("POST", f"/plans/{pid}/rollback")] = (200, {"status": "rolled_back", "rollback": []})

    run(tools.rollback_plan(pid, __event_call__=Dialog(False)))
    assert ("POST", f"/plans/{pid}/rollback") not in requests(tools)

    dialog = Dialog(True)
    result = json.loads(run(tools.rollback_plan(pid, __event_call__=dialog)))
    assert "ib-x" in dialog.message()
    assert result["ok"] is True
    rollback = next(c for c in tools.calls if c[:2] == ("POST", f"/plans/{pid}/rollback"))
    assert rollback[2] == {"hash": "h" * 64}
