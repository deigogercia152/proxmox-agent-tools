"""Read hook, run as Claude Code runs it: only files the user attached may be read."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".claude" / "hooks" / "read-uploads-only.py"
SETTINGS = ROOT / ".claude" / "settings.json"


def run(home, tool_input):
    event = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": tool_input}
    proc = subprocess.run(
        [sys.executable, str(HOOK)], input=event if isinstance(event, str) else json.dumps(event),
        capture_output=True, text=True, env={**os.environ, "HOME": str(home)}, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]


@pytest.fixture
def home(tmp_path):
    upload = tmp_path / ".claude" / "uploads" / "session"
    upload.mkdir(parents=True)
    (upload / "abc-consumo.csv").write_text("time,watts\n")
    (tmp_path / ".claude" / ".credentials.json").write_text("{}")
    return tmp_path


def test_an_attached_file_is_allowed(home):
    assert run(home, {"file_path": str(home / ".claude/uploads/session/abc-consumo.csv")}) == "allow"


@pytest.mark.parametrize(
    "path",
    [
        "/proc/1/environ",
        "/workspace/.mcp.json",
        "{home}/.claude/.credentials.json",
        "{home}/.claude/uploads",  # the folder itself
        "{home}/.claude/uploads/session/../../.credentials.json",
        "{home}/.claude/uploads-evil/x",
        ".claude/uploads/session/abc-consumo.csv",  # relative
    ],
)
def test_everything_else_is_denied(home, path):
    assert run(home, {"file_path": path.format(home=home)}) == "deny"


def test_a_symlink_out_of_the_uploads_is_denied(home):
    link = home / ".claude/uploads/session/link.csv"
    link.symlink_to(home / ".claude/.credentials.json")
    assert run(home, {"file_path": str(link)}) == "deny"


def test_garbage_input_is_denied(home):
    assert run(home, {}) == "deny"
    proc = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True, check=False)
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_settings_route_read_to_the_hook_and_keep_the_rest_denied():
    settings = json.loads(SETTINGS.read_text())
    deny = settings["permissions"]["deny"]
    assert "Read" not in deny
    for tool in ("Bash", "Edit", "Write", "Glob", "Grep", "WebFetch", "WebSearch"):
        assert tool in deny
    for rule in ("Read(//proc/**)", "Read(//workspace/**)", "Read(//home/node/.claude/.credentials.json)"):
        assert rule in deny
    hooks = [h for h in settings["hooks"]["PreToolUse"] if h["matcher"] == "Read"]
    assert len(hooks) == 1 and "read-uploads-only.py" in hooks[0]["hooks"][0]["command"]
