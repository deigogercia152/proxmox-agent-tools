"""Turn the ansible.posix.json callback output into the report shown to the human.

The dialog is built from this report, which comes from the real rehearsal, never
from the model's description of the plan.
"""

from __future__ import annotations

import difflib
import json
from typing import Any

from ..catalog.redact import redact
from .filter import FLAGGED_MODULES, short_module

MAX_DIFF_LINES = 120
MAX_DIALOG_CHARS = 6000


def _diff_text(diff: Any) -> str:
    """Render Ansible's diff structures (dict or list of dicts) as unified text."""
    items = diff if isinstance(diff, list) else [diff] if diff else []
    chunks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("prepared"):
            chunks.append(str(item["prepared"]))
            continue
        before, after = item.get("before"), item.get("after")
        if before is None and after is None:
            continue
        if not isinstance(before, str) or not isinstance(after, str):
            before = json.dumps(before, indent=1, sort_keys=True, default=str)
            after = json.dumps(after, indent=1, sort_keys=True, default=str)
        lines = difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=str(item.get("before_header", "before")),
            tofile=str(item.get("after_header", "after")),
            lineterm="",
        )
        chunks.append("\n".join(lines))
    lines = "\n".join(c for c in chunks if c).splitlines()
    if len(lines) > MAX_DIFF_LINES:
        lines = lines[:MAX_DIFF_LINES] + [f"[... {len(lines) - MAX_DIFF_LINES} more diff lines ...]"]
    return redact("\n".join(lines))


def _status(result: dict[str, Any]) -> str:
    if result.get("unreachable"):
        return "unreachable"
    if result.get("failed"):
        return "failed"
    if result.get("skipped"):
        return "skipped"
    return "changed" if result.get("changed") else "ok"


def parse(raw: str, check: bool) -> dict[str, Any]:
    """Parse the JSON callback output. Unparseable output becomes a failed report with its tail."""
    try:
        start = raw.index("{")
        data = json.loads(raw[start:])
    except ValueError:
        return {"ok": False, "check": check, "tasks": [], "stats": {}, "error": redact(raw[-4000:]) or "No output"}

    tasks = []
    for play in data.get("plays", []):
        play_name = play.get("play", {}).get("name", "")
        for task in play.get("tasks", []):
            info = task.get("task", {})
            for host, result in (task.get("hosts") or {}).items():
                module = short_module(str(result.get("action", "")))
                status = _status(result)
                entry = {
                    "play": play_name,
                    "task": info.get("name", ""),
                    "host": host,
                    "module": module,
                    "status": status,
                }
                if module in FLAGGED_MODULES:
                    # check mode skips these: their effect is unknown until apply.
                    entry["unpredictable"] = True
                diff = _diff_text(result.get("diff"))
                if diff:
                    entry["diff"] = diff
                if status in ("failed", "unreachable"):
                    entry["message"] = redact(str(result.get("msg") or result.get("stderr") or "")[:2000])
                tasks.append(entry)

    stats = data.get("stats", {})
    failed = any(s.get("failures") or s.get("unreachable") for s in stats.values())
    return {"ok": not failed, "check": check, "tasks": tasks, "stats": stats}


def dialog(plan: dict[str, Any]) -> str:
    """Markdown message for the Open WebUI confirmation, built only from runner data."""
    report = plan["check"]
    lines = [
        f"**{plan['title']}**",
        f"Tier: **{plan['tier'].upper()}**" + (f" · phase {plan['phase']}" if plan.get("phase") else ""),
        f"Targets: {', '.join(plan['targets'])}",
        f"Plan hash: `{plan['hash'][:16]}`",
    ]
    if plan["tier"] == "host":
        lines.append("⚠️ **This plan changes the Proxmox HOST.** Review every task.")
    if not report["ok"]:
        lines.append("⚠️ **The rehearsal failed.** Approving runs it for real anyway; read the errors below.")
    if plan.get("snapshots"):
        lines.append("Snapshots before apply: " + ", ".join(plan["snapshots"]))
    if plan.get("no_snapshot"):
        lines.append("⚠️ No snapshot possible for: " + ", ".join(plan["no_snapshot"]))
    flagged = [t for t in report["tasks"] if t.get("unpredictable")]
    if flagged:
        lines.append("\n⚠️ **Not predictable in check mode** (shell/command run only on apply):")
        lines += [f"- {t['host']}: {t['task']} ({t['module']})" for t in flagged]
    changes = [t for t in report["tasks"] if t["status"] in ("changed", "failed", "unreachable")]
    lines.append(f"\n**Changes ({len(changes)})**")
    for t in changes:
        lines.append(f"- [{t['status']}] {t['host']}: {t['task'] or t['module']}")
        if t.get("message"):
            lines.append(f"  > {t['message'][:300]}")
        if t.get("diff"):
            lines.append("```diff\n" + t["diff"] + "\n```")
    if plan.get("doc"):
        lines.append(f"\n**Documentation**: {plan['doc']['file']}")
        if plan["doc"].get("diff"):
            lines.append("```diff\n" + plan["doc"]["diff"][:1500] + "\n```")
    text = "\n".join(lines)
    if len(text) > MAX_DIALOG_CHARS:
        text = text[:MAX_DIALOG_CHARS] + f"\n\n[... truncated; full report: get_plan('{plan['id']}') ...]"
    return text
