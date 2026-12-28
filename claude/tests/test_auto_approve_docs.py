"""The doc approval hook, run as Claude Code runs it: JSON on stdin, decision JSON on stdout."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".claude" / "hooks" / "auto-approve-docs.py"
SETTINGS = ROOT / ".claude" / "settings.json"
TOOL = "mcp__infra-actions__"


def run(tmp_path, tool, **tool_input):
    event = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": TOOL + tool, "tool_input": tool_input}
    proc = subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(event), capture_output=True, text=True,
        env={**os.environ, "HOME": str(tmp_path)}, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    return out["permissionDecision"]


def test_a_clean_documentation_note_is_allowed(tmp_path):
    assert run(tmp_path, "create_doc_note", note="documentacion/cambios/2026-10-27-x.md", token="doc-clean-abc") == "allow"
    assert run(tmp_path, "update_doc_note", note="documentacion/maquinas/1001.md", token="doc-clean-abc") == "allow"


@pytest.mark.parametrize(
    "note,token",
    [
        ("buenas-practicas/documentacion.md", "doc-clean-abc"),  # rules: always the user
        ("documentacion/../buenas-practicas/x.md", "doc-clean-abc"),
        ("otra/x.md", "doc-clean-abc"),
        ("documentacion/x.md", "doc-review-abc"),  # the server suspected a secret
        ("documentacion/x.md", "forged"),
        ("documentacion/x.md", ""),
    ],
)
def test_anything_else_asks(tmp_path, note, token):
    assert run(tmp_path, "create_doc_note", note=note, token=token) == "ask"


def test_a_secret_in_repeated_content_asks_even_with_a_clean_token(tmp_path):
    decision = run(tmp_path, "create_doc_note", note="documentacion/x.md", token="doc-clean-a", content="TS_AUTHKEY=tskey-auth-k12345678901")
    assert decision == "ask"
    assert run(tmp_path, "create_doc_note", note="documentacion/x.md", token="doc-clean-a", content="clave: {{ secret_ts }}") == "allow"


def test_batches_follow_the_server_verdict(tmp_path):
    assert run(tmp_path, "apply_doc_batch", token="batch-clean-abc") == "allow"
    assert run(tmp_path, "apply_doc_batch", token="batch-review-abc") == "ask"


def test_other_tools_and_garbage_input_ask(tmp_path):
    assert run(tmp_path, "apply_plan", plan_id="a" * 16, hash="h") == "ask"
    proc = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True,
                          env={**os.environ, "HOME": str(tmp_path)}, check=False)  # fmt: skip
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_every_decision_is_logged(tmp_path):
    run(tmp_path, "create_doc_note", note="documentacion/a.md", token="doc-clean-x")
    run(tmp_path, "create_doc_note", note="buenas-practicas/a.md", token="doc-clean-x")
    lines = [json.loads(line) for line in (tmp_path / ".claude/logs/doc-approvals.log").read_text().splitlines()]
    assert [(e["note"], e["decision"]) for e in lines] == [("documentacion/a.md", "allow"), ("buenas-practicas/a.md", "ask")]


def test_settings_route_the_doc_writes_to_the_hook_and_not_to_ask_rules():
    import re

    settings = json.loads(SETTINGS.read_text())
    ask = settings["permissions"]["ask"]
    (group,) = [g for g in settings["hooks"]["PreToolUse"] if "auto-approve-docs.py" in g["hooks"][0]["command"]]
    for tool in ("create_doc_note", "update_doc_note", "apply_doc_batch"):
        # An ask rule would still prompt whatever the hook says, and an allow rule would skip it.
        assert TOOL + tool not in ask and TOOL + tool not in settings["permissions"]["allow"]
        assert re.fullmatch(group["matcher"], TOOL + tool)
    assert not re.fullmatch(group["matcher"], TOOL + "apply_plan")
    assert "auto-approve-docs.py" in group["hooks"][0]["command"]
    assert TOOL + "apply_plan" in ask


def test_yolo_tools_are_left_to_the_runner_and_nothing_else_is_relaxed(tmp_path):
    import re

    assert run(tmp_path, "yolo_exec", target="guest-nw", command="id") == "allow"
    assert run(tmp_path, "yolo_write_file", target="guest-nw", path="/etc/x", content="y") == "allow"
    settings = json.loads(SETTINGS.read_text())
    matcher = settings["hooks"]["PreToolUse"][0]["matcher"]
    for tool in ("yolo_exec", "yolo_write_file"):
        assert re.fullmatch(matcher, TOOL + tool) and TOOL + tool not in settings["permissions"]["ask"]
    assert settings["permissions"]["defaultMode"] != "bypassPermissions"
    assert settings["permissions"]["disableBypassPermissionsMode"] == "disable"
