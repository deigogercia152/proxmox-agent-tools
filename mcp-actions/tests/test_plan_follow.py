"""apply_plan returns quickly, get_plan can be trimmed, cancel_plan stops a run."""

from conftest import Harness

PID = "b" * 16
HASH = "h" * 64
APPLYING = {"id": PID, "hash": HASH, "status": "applying", "title": "Rules", "dialog": "x" * 15000}


def test_apply_returns_applying_without_waiting_for_a_long_plan():
    h = Harness(plan_apply_wait_seconds=0)
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**APPLYING, "status": "checked"})

    def runner_side(method, path, body):
        if path.endswith("/approve"):
            h.runner.responses[("GET", f"/plans/{PID}")] = (200, APPLYING)

    h.runner.hook = runner_side
    result = h.call("apply_plan", plan_id=PID, hash=HASH)
    assert result["ok"] is True and result["id"] == PID and result["status"] == "applying"
    assert "status_only" in result["next"] and "cancel_plan" in result["next"]


def test_the_apply_wait_is_capped_far_below_the_client_limit(monkeypatch):
    from app.config import load_settings

    monkeypatch.setenv("MCP_ACTIONS_API_KEY", "k" * 40)
    monkeypatch.setenv("PLAN_APPLY_WAIT_SECONDS", "3600")
    assert load_settings().plan_apply_wait_seconds <= 60


def test_status_only_returns_status_error_and_a_task_summary_not_the_report(h):
    failed = {
        **APPLYING,
        "status": "failed",
        "failure": "timeout",
        "error": "The run timed out",
        "apply": {"tasks": [
            {"host": "guest-nw", "task": "copy rules", "status": "changed"},
            {"host": "guest-nw", "task": "load rules", "status": "failed", "message": "timed out"},
        ]},
    }  # fmt: skip
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, failed)
    result = h.call("get_plan", plan_id=PID, status_only=True)
    assert set(result) == {"ok", "id", "status", "error", "failure", "tasks_summary"}
    assert result["status"] == "failed" and result["failure"] == "timeout"
    assert result["tasks_summary"]["counts"] == {"changed": 1, "failed": 1}
    assert result["tasks_summary"]["failed"] == [{"host": "guest-nw", "task": "load rules", "message": "timed out"}]
    assert len(str(result)) < 1000


def test_fields_pick_only_what_is_asked(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**APPLYING, "status": "applied", "apply": {"tasks": [
        {"host": "media", "task": "ip", "status": "ok", "output": {"stdout": "inet 10.0.0.21/24"}}]}})  # fmt: skip
    result = h.call("get_plan", plan_id=PID, fields=["status", "tasks"])
    assert set(result) == {"ok", "id", "status", "tasks"}
    assert result["tasks"][0]["output"] == {"stdout": "inet 10.0.0.21/24"}
    assert h.call("get_plan", plan_id=PID, fields=["nonsense"])["ok"] is False


def test_get_plan_without_options_still_returns_the_full_report(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**APPLYING, "status": "checked"})
    result = h.call("get_plan", plan_id=PID)
    assert result["report"] == APPLYING["dialog"] and result["hash"] == HASH


def test_apply_of_a_replaced_plan_names_the_new_plan_and_approves_nothing(h):
    h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**APPLYING, "status": "superseded", "superseded_by": "c" * 16})
    result = h.call("apply_plan", plan_id=PID, hash=HASH)
    assert result["ok"] is False and result["superseded_by"] == "c" * 16 and "c" * 16 in result["error"]
    assert not any(path.endswith("/approve") for _, path in h.runner.requests())


def test_cancel_plan_asks_the_runner_and_reports_the_final_status(h):
    def runner_side(method, path, body):
        if path.endswith("/cancel"):
            h.runner.responses[("GET", f"/plans/{PID}")] = (200, {**APPLYING, "status": "cancelled", "error": "Cancelled"})

    h.runner.hook = runner_side
    result = h.call("cancel_plan", plan_id=PID)
    assert ("POST", f"/plans/{PID}/cancel") in h.runner.requests()
    assert result["status"] == "cancelled"


def test_cancel_plan_passes_the_runner_refusal(h):
    h.runner.responses[("POST", f"/plans/{PID}/cancel")] = (409, {"detail": "Plan is applied"})
    result = h.call("cancel_plan", plan_id=PID)
    assert result["ok"] is False and result["status"] == 409


def test_cancel_plan_is_a_write_tool_and_checks_the_plan_id(h):
    tools = {t.name: t for t in h.tool_names()}
    assert tools["cancel_plan"].annotations.read_only_hint is False
    assert h.call("cancel_plan", plan_id="../x")["ok"] is False
    assert h.runner.calls == []
