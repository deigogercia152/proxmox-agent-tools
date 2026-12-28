"""Ansible plans: propose (rehearsal only), apply bound to the runner hash, rollback bound to its hash."""

import json

PID = "a" * 16
HASH = "h" * 64
CHECKED = {
    "id": PID,
    "title": "Deploy",
    "hash": HASH,
    "status": "checked",
    "dialog": "**Deploy**\n- [changed] media: compose\n```diff\n+image: vw\n```",
    "confirm": "**Deploy**\nPlan hash: `hhhh`\nChanges: 1",
    "check": {"tasks": [{"host": "media", "task": "compose", "status": "changed", "secret": "s"}]},
}


def approves(h):
    return [c for c in h.runner.calls if c[1].endswith("/approve")]


def test_propose_returns_the_runner_report_and_hash_and_applies_nothing(h):
    h.runner.responses[("POST", "/plans")] = (200, CHECKED)
    result = h.call("propose_plan", title="Deploy", playbook="- hosts: media")
    assert result["ok"] is True and result["id"] == PID and result["status"] == "checked"
    assert result["report"] == CHECKED["dialog"]
    assert result["hash"] == HASH
    assert "apply_plan" in result["next"]
    assert result["tasks"] == [{"host": "media", "task": "compose", "status": "changed"}]
    assert approves(h) == [] and not any(c[1].endswith("/reject") for c in h.runner.calls)


def test_propose_sends_the_parsed_files_and_checks(h):
    h.runner.responses[("POST", "/plans")] = (200, CHECKED)
    h.call("propose_plan", title="x", playbook="- hosts: media", files_json='{"files/a": "b"}', health_checks_json='[{"target": "media", "port": 80}]')
    (body,) = h.runner.bodies("POST", "/plans")
    assert body["files"] == {"files/a": "b"} and body["health_checks"] == [{"target": "media", "port": 80}]
    assert body["doc_note"] is None and body["revises"] is None


def test_plan_refused_by_the_runner_is_reported_as_not_ok(h):
    h.runner.responses[("POST", "/plans")] = (422, {"detail": {"errors": ["lookups run on the runner"]}})
    result = h.call("propose_plan", title="x", playbook="- hosts: media")
    assert result["ok"] is False and result["status"] == 422


def test_plan_files_must_be_json(h):
    result = h.call("propose_plan", title="x", playbook="- hosts: media", files_json="not json")
    assert result["ok"] is False
    assert h.runner.calls == []


def test_get_plan_returns_the_report_and_the_hash_when_checked(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    result = h.call("get_plan", plan_id=PID)
    assert result["ok"] is True and result["status"] == "checked"
    assert result["report"] == CHECKED["dialog"] and result["hash"] == HASH
    assert "confirm" not in result


def test_get_plan_gives_no_hash_for_a_plan_that_cannot_be_applied(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": "applied"})
    assert "hash" not in h.call("get_plan", plan_id=PID)


def test_apply_with_the_runner_hash_approves_it_and_polls_to_the_final_status(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    polls = []

    def runner_side(method, path, body):
        if path.endswith("/approve"):
            h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": "applying"})
        elif method == "GET" and h.runner.responses[("GET", f"/plans/{PID}")][1]["status"] == "applying":
            polls.append(path)
            if len(polls) == 2:
                h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": "applied", "apply": {"tasks": []}})

    h.runner.hook = runner_side
    result = h.call("apply_plan", plan_id=PID, hash=HASH)
    (approve,) = approves(h)
    assert approve[2] == {"hash": HASH}
    assert result["ok"] is True and result["status"] == "applied"
    assert len(polls) >= 2


def test_apply_with_a_wrong_hash_is_refused_and_never_approved(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, CHECKED)
    result = h.call("apply_plan", plan_id=PID, hash="x" * 64)
    assert result["ok"] is False
    assert approves(h) == []


def test_apply_of_a_plan_that_is_not_checked_is_refused(h):
    for state in ("applied", "rejected", "applying", "failed"):
        h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**CHECKED, "status": state})
        result = h.call("apply_plan", plan_id=PID, hash=HASH)
        assert result["ok"] is False and result["status"] == state
    assert approves(h) == []


def test_plan_ids_cannot_reach_other_runner_paths(h):
    for tool in ("get_plan", "preview_rollback_plan"):
        result = h.call(tool, plan_id="../proxmox/policy")
        assert result["ok"] is False
    assert h.call("apply_plan", plan_id="x/../../docs", hash=HASH)["ok"] is False
    assert h.runner.calls == []


def test_rollback_preview_returns_the_snapshot_list_and_hash(h):
    pid = "b" * 16
    h.runner.responses[("GET", f"/plans/{pid}/rollback")] = (200, {"hash": HASH, "dialog": "- media -> snapshot `ib-x`"})
    result = h.call("preview_rollback_plan", plan_id=pid)
    assert result["ok"] is True and result["hash"] == HASH and "ib-x" in result["report"]
    assert ("POST", f"/plans/{pid}/rollback") not in h.runner.requests()


def test_rollback_posts_only_the_current_runner_hash(h):
    pid = "b" * 16
    h.runner.responses[("GET", f"/plans/{pid}/rollback")] = (200, {"hash": HASH, "dialog": "- media"})
    h.runner.responses[("POST", f"/plans/{pid}/rollback")] = (200, {"status": "rolled_back", "rollback": []})

    assert h.call("rollback_plan", plan_id=pid, hash="x" * 64)["ok"] is False
    assert ("POST", f"/plans/{pid}/rollback") not in h.runner.requests()

    result = h.call("rollback_plan", plan_id=pid, hash=HASH)
    assert result["ok"] is True
    assert h.runner.bodies("POST", f"/plans/{pid}/rollback") == [{"hash": HASH}]
    assert "secret" not in json.dumps(result)


def test_propose_passes_patch_and_doc_options_only_when_used(h):
    h.runner.responses[("POST", "/plans")] = (200, CHECKED)
    h.call("propose_plan", title="x", playbook="- hosts: media")
    h.call("propose_plan", title="x", patch="@@ -1 +1 @@\n-a\n+b\n", revises=PID, doc_note="documentacion/a.md",
           doc_content="- linea", doc_mode="append_section", doc_on_failure=True)  # fmt: skip
    plain, patched = h.runner.bodies("POST", "/plans")
    assert not {"patch", "doc_mode", "doc_on_failure"} & set(plain)
    assert patched["patch"].startswith("@@") and patched["playbook"] == "" and patched["revises"] == PID
    assert patched["doc_mode"] == "append_section" and patched["doc_on_failure"] is True
