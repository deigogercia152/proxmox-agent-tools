"""Turn the ansible.posix.json callback output into the report shown to the human.

The dialog is built from this report, which comes from the real rehearsal, never
from the model's description of the plan.
"""

from __future__ import annotations

import difflib
import json
from typing import Any

from ..catalog.redact import redact
from .filter import FLAGGED_MODULES, SKIPPED_IN_CHECK, short_module

MAX_DIFF_LINES = 120
MAX_DIALOG_CHARS = 6000
MAX_OUTPUT_CHARS = 2000
SHOW_OUTPUT = "ib_show_output"
_TASK_LISTS = ("tasks", "pre_tasks", "post_tasks", "handlers", "block", "rescue", "always")


def output_tasks(plays: Any) -> list[str]:
    """Names of the tasks whose output the report shows: `vars: {ib_show_output: true}` or tag ib_show_output.

    A bare `ib_show_output: true` task key is not valid Ansible (unknown task keyword), hence a var or a tag.
    """
    names: list[str] = []

    def walk(items: Any) -> None:
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            tags = item.get("tags")
            tags = [tags] if isinstance(tags, str) else tags if isinstance(tags, list) else []
            variables = item.get("vars") if isinstance(item.get("vars"), dict) else {}
            if item.get("name") and (variables.get(SHOW_OUTPUT) in (True, "true", "yes") or SHOW_OUTPUT in tags):
                names.append(str(item["name"]))
            for key in _TASK_LISTS:
                walk(item.get(key))

    walk(plays)
    return names


def _clip(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + f"[... {len(text) - MAX_OUTPUT_CHARS} more characters ...]"
    return redact(text)


def _output(result: dict[str, Any], module: str) -> dict[str, str]:
    """stdout/stderr (or a debug msg), truncated and redacted. no_log results arrive censored by Ansible."""
    if module == "debug":
        shown = {k: result[k] for k in ("msg",) if k in result} or {
            k: v for k, v in result.items() if not k.startswith("_") and k not in ("action", "changed", "failed")
        }
        return {k: _clip(v) for k, v in shown.items()}
    return {k: _clip(result[k]) for k in ("stdout", "stderr", "msg") if result.get(k)}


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


def parse(
    raw: str, check: bool, show: frozenset[str] | set[str] = frozenset(), probes: frozenset[str] | set[str] = frozenset()
) -> dict[str, Any]:
    """Parse the JSON callback output. Unparseable output becomes a failed report with its tail.

    `show` names the tasks whose output is kept (see output_tasks); debug tasks always show theirs.
    """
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
                if check and entry["task"] in probes:
                    entry["probe"] = True  # a vetted read-only command: it really ran in the rehearsal
                elif module in FLAGGED_MODULES:
                    # check mode skips these: their effect is unknown until apply.
                    entry["unpredictable"] = True
                diff = _diff_text(result.get("diff"))
                if diff:
                    entry["diff"] = diff
                if status in ("failed", "unreachable"):
                    entry["message"] = redact(str(result.get("msg") or result.get("stderr") or "")[:2000])
                if status != "skipped" and (module == "debug" or entry["task"] in show):
                    output = _output(result, module)
                    if output:
                        entry["output"] = output
                tasks.append(entry)

    stats = data.get("stats", {})
    failed = any(s.get("failures") or s.get("unreachable") for s in stats.values())
    return {"ok": not failed, "check": check, "tasks": tasks, "stats": stats}


def timed_out(run: dict[str, Any]) -> bool:
    """True when Ansible's own task_timeout stopped a task."""
    return any("timed out" in str(t.get("message", "")).lower() for t in run.get("tasks", []) if t["status"] == "failed")


def _header(plan: dict[str, Any]) -> list[str]:
    """What the plan is, where it runs and every warning: shared by the full report and the confirmation."""
    report = plan["check"]
    lines = [
        f"**{plan['title']}**",
        f"Tier: **{plan['tier'].upper()}**" + (f" · phase {plan['phase']}" if plan.get("phase") else ""),
        f"Targets: {', '.join(plan['targets'])}",
        f"Plan hash: `{plan['hash'][:16]}`",
    ]
    if plan.get("stale"):
        lines.append("⚠️ **Old plan: the system may have changed since this rehearsal.** Propose it again to apply it.")
    lines += [f"⚠️ {w}" for w in plan.get("warnings") or []]
    if plan["tier"] == "host":
        lines.append("⚠️ **This plan changes the Proxmox HOST.** Review every task.")
    if not report["ok"]:
        lines.append("⚠️ **The rehearsal failed.** Approving runs it for real anyway; read the errors below.")
    if plan.get("snapshots"):
        lines.append("Snapshots before apply: " + ", ".join(plan["snapshots"]))
    if plan.get("no_snapshot"):
        lines.append("⚠️ No snapshot possible for: " + ", ".join(plan["no_snapshot"]))
    return lines


def _skipped(plan: dict[str, Any]) -> list[str]:
    return [f for f in plan.get("flagged") or [] if f.endswith(SKIPPED_IN_CHECK)]


def _changes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in plan["check"]["tasks"] if t["status"] in ("changed", "failed", "unreachable")]


def confirm(plan: dict[str, Any]) -> str:
    """Short text for the Open WebUI confirmation, which cannot scroll: the full report is shown in the chat."""
    flagged = [t for t in plan["check"]["tasks"] if t.get("unpredictable")]
    lines = _header(plan)
    skipped = _skipped(plan)
    lines.append(
        f"Changes: {len(_changes(plan))}"
        + (f" · not predictable in check mode: {len(flagged)}" if flagged else "")
        + (f" · skipped in rehearsal: {len(skipped)}" if skipped else "")
    )
    lines += [f"- ⚠️ {t['host']}: {t['task']} ({t['module']})" for t in flagged[:3]]
    if len(flagged) > 3:
        lines.append(f"- ... and {len(flagged) - 3} more")
    lines.append(f"\nApprove only if this matches the full report of plan `{plan['id']}` in the chat.")
    return "\n".join(lines)


def dialog(plan: dict[str, Any]) -> str:
    """Full Markdown report of the rehearsal, built only from runner data."""
    report = plan["check"]
    lines = _header(plan)
    flagged = [t for t in report["tasks"] if t.get("unpredictable")]
    if flagged:
        lines.append("\n⚠️ **Not predictable in check mode** (shell/command run only on apply):")
        lines += [f"- {t['host']}: {t['task']} ({t['module']})" for t in flagged]
    skipped = _skipped(plan)
    if skipped:
        lines.append("\n⚠️ **Skipped during the rehearsal** (they run only on apply; their effect is not shown):")
        lines += [f"- {s}" for s in skipped]
    changes = _changes(plan)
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
