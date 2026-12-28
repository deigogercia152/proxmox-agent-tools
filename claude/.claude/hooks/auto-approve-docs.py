#!/usr/bin/env python3
"""PreToolUse hook: approve documentation writes without a prompt, ask for everything else.

Registered in settings.json for the infra-actions doc write tools. It answers "allow" only when
every condition holds; any doubt answers "ask", so Claude Code shows its usual prompt:

- create_doc_note / update_doc_note: the note is under documentacion/ (never buenas-practicas/,
  whose rules the user always reviews), the token prefix says the server found it clean, and
  the content, if the call repeats it, has no secret-looking value.
- apply_doc_batch: the token prefix says the server found the whole batch clean.
- yolo_exec / yolo_write_file: allowed, because the runner refuses them unless the user switched
  Yolo on outside the chat (ib-yolo on the management VM) for that target; never a global bypass.

The token prefix is set by mcp-actions when it previews the write (it holds the content); only
tokens it issued are accepted, so a prefix cannot be forged. Settings `ask` rules still win over
this hook, so these tools must not be listed under `ask`.

Every decision is appended to ~/.claude/logs/doc-approvals.log. Standard library only.
Output format: https://code.claude.com/docs/en/hooks (PreToolUse decision control).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

DOCS = "documentacion/"
GUIDELINES = "buenas-practicas/"
LOG = Path(os.path.expanduser("~/.claude/logs/doc-approvals.log"))

# Same heuristic as mcp-actions/app/secrets_scan.py (this hook must run on its own).
_SECRETS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(pass(word|wd)?|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|auth[_-]?key)\b"
        r"\s*[:=]\s*[\"']?(?P<value>[^\s\"'`|,;]{6,})"
    ),
    re.compile(r"[a-z][a-z0-9+.-]*://[^\s/:@]+:(?P<value>[^\s/@]{3,})@"),
    re.compile(
        r"\b(gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|tskey-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
        r"xox[abpr]-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"
    ),
]
_NOT_A_VALUE = re.compile(r"^(\{\{.*|<.*>|\[?REDACTED\]?|\$\{?[A-Za-z_].*|\*+|x+|\.\.\.|secret_[a-z0-9_]+.*)$", re.IGNORECASE)


def has_secret(text: str) -> bool:
    for pattern in _SECRETS:
        for match in pattern.finditer(text):
            value = match.groupdict().get("value")
            if value is None or not _NOT_A_VALUE.match(value):
                return True
    return False


def decide(tool: str, args: dict) -> tuple[str, str]:
    """(decision, reason) for one tool call."""
    action = tool.rsplit("__", 1)[-1]
    token = str(args.get("token") or "")
    if action in ("create_doc_note", "update_doc_note"):
        note = str(args.get("note") or "").strip()
        parts = note.split("/")
        if not note.startswith(DOCS) or note.startswith(GUIDELINES) or any(p in ("", ".", "..") for p in parts):
            return "ask", f"{note or '(no note)'} is not a documentacion/ note"
        if not token.startswith("doc-clean-"):
            return "ask", "the server did not mark this write as clean (guidelines or a suspected secret)"
        if has_secret(str(args.get("content") or "")):
            return "ask", "the content looks like it holds a secret"
        return "allow", f"documentation note {note}"
    if action == "apply_doc_batch":
        if not token.startswith("batch-clean-"):
            return "ask", "the batch touches buenas-practicas/ or may hold a secret"
        return "allow", "batch of documentation notes"
    if action in ("yolo_exec", "yolo_write_file"):
        # The runner refuses unless the user switched Yolo on, outside the chat, for this very target:
        # while it is on, the user chose not to be asked. No other tool is relaxed.
        return "allow", f"Yolo action on {args.get('target')!r} (the runner checks that the user enabled it)"
    return "ask", f"{tool} is not a documentation write"


def log(tool: str, args: dict, decision: str, reason: str) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tool": tool,
            "note": args.get("note"),
            "decision": decision,
            "reason": reason,
        }
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # a log problem must not turn into an approval or a block


def main() -> int:
    try:
        event = json.load(sys.stdin)
        tool, args = str(event.get("tool_name") or ""), event.get("tool_input") or {}
        if not isinstance(args, dict):
            raise ValueError("tool_input is not an object")
        decision, reason = decide(tool, args)
    except (ValueError, AttributeError) as exc:
        tool, args, decision, reason = "?", {}, "ask", f"unreadable hook input: {exc}"
    log(tool, args, decision, reason)
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": f"auto-approve-docs: {reason}",
            }
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
