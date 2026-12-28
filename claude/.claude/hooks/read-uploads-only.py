#!/usr/bin/env python3
"""PreToolUse hook for Read: allow only the files the user attached, deny every other path.

Remote Control saves the files the user attaches under ~/.claude/uploads/<session>/. The agent may
read those and nothing else: not the login (~/.claude/.credentials.json), not the MCP keys
(/proc/1/environ, the workspace). The path is resolved first, so `..` and symlinks cannot leave the
folder. Any doubt (bad input, a relative path, an error) denies. Standard library only.
Output format: https://code.claude.com/docs/en/hooks (PreToolUse decision control).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def uploads() -> Path:
    return Path(os.path.expanduser("~/.claude/uploads")).resolve()


def decide(args: dict) -> tuple[str, str]:
    raw = args.get("file_path")
    if not isinstance(raw, str) or not os.path.isabs(raw):
        return "deny", "Read needs an absolute path to a file the user attached"
    path = Path(raw).resolve()
    if path != uploads() and uploads() in path.parents:
        return "allow", f"attached file {path.name}"
    return "deny", f"Read only opens the files the user attaches (under {uploads()}), not {raw}"


def main() -> int:
    try:
        event = json.load(sys.stdin)
        args = event.get("tool_input") or {}
        decision, reason = decide(args) if isinstance(args, dict) else ("deny", "tool_input is not an object")
    except Exception as exc:  # fail closed
        decision, reason = "deny", f"unreadable hook input: {type(exc).__name__}"
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": f"read-uploads-only: {reason}",
            }
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
