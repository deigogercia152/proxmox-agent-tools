"""MCP tools for Claude Code: the write actions of openwebui/infra_brain_actions.py.

Human approval is the Claude Code permission prompt. Claude Code settings allow every preview_* and read
tool and ask for every executing tool, so each guarded action is split in two:

- preview_<action>(args): the runner dry run; returns the runner-validated plan and a single-use token.
- <action>(args, token): runs only with an unexpired token issued for exactly these arguments, after a
  fresh dry run still yields the previewed plan. A create executes the VMID shown in the preview.

Plans need no token: apply_plan and rollback_plan take the hash the runner rendered with the report.
"""

import asyncio
import hmac
import json
import re
import time
from typing import Any, Optional

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from app.config import Settings
from app.runner import RunnerClient
from app.secrets_scan import secret_findings
from app.tokens import TokenStore, canonical

PLAN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Token prefixes are the server's verdict on a doc write, readable by the Claude Code hook without the content:
# "clean" = only documentation notes and no secret-looking values; "review" = guidelines or a suspected secret.
DOC_CLEAN, DOC_REVIEW = "doc-clean-", "doc-review-"
BATCH_CLEAN, BATCH_REVIEW = "batch-clean-", "batch-review-"
MAX_BATCH = 100

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

INSTRUCTIONS = (
    "Write actions on the home lab through the Infra-Brain runner. Every guarded action is two calls: "
    "preview_<action> returns the plan validated by the runner and a token; show that plan to the user, "
    "then call <action> with exactly the same arguments plus the token. The user approves that call in the "
    "Claude Code permission prompt. Plans: propose_plan rehearses, show its report, and call apply_plan with "
    "its id and hash only when the user asks to apply it. apply_plan returns quickly: while the plan is still "
    "applying, follow it with get_plan(plan_id, status_only=true); cancel_plan stops a run that hangs."
)

# get_plan(status_only=true) returns exactly these fields.
STATUS_FIELDS = ("status", "error", "failure", "tasks_summary")
PLAN_FIELDS = (
    "status", "error", "failure", "tasks_summary", "tasks", "report", "hash", "title", "tier", "phase", "targets",
    "warnings", "stale", "health", "doc", "doc_result", "snapshots", "snapshots_taken", "superseded_by", "revises",
    "recorded", "check", "apply", "created_at", "approved_at", "finished_at",
)  # fmt: skip


def _dumps(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


def _refuse(error: str, **extra: Any) -> str:
    return _dumps({"ok": False, **extra, "error": error})


def _result(status: int, payload: Any) -> str:
    if status >= 400:
        detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
        return _dumps({"ok": False, "status": status, "error": detail})
    return _dumps({"ok": True, **(payload if isinstance(payload, dict) else {"result": payload})})


def _tasks(plan: dict) -> list[dict]:
    run = plan.get("apply") or plan.get("check") or {}
    keep = ("host", "task", "module", "status", "message", "output")
    return [{k: t[k] for k in keep if k in t} for t in run.get("tasks", [])]


def _tasks_summary(plan: dict) -> dict:
    """Counts per task status, plus the failed tasks with their message: a few hundred bytes, not the report."""
    tasks = _tasks(plan)
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t.get("status", "?")] = counts.get(t.get("status", "?"), 0) + 1
    failed = [
        {k: t[k] for k in ("host", "task", "message") if k in t} for t in tasks if t.get("status") in ("failed", "unreachable")
    ]
    return {"run": "apply" if plan.get("apply") else "check", "counts": counts, "failed": failed}


def _plan_summary(plan: dict) -> dict:
    """Status and per-task outcome, never the secret values."""
    keep = ("id", "status", "failure", "tier", "phase", "targets", "error", "warnings", "stale", "health", "doc_result", "recorded")
    summary = {k: plan[k] for k in keep if k in plan}
    summary["tasks"] = _tasks(plan)
    return {"ok": plan.get("status") in ("applied", "checked"), **summary}


def _same_hash(given: str, expected: Any) -> bool:
    return isinstance(expected, str) and bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


# --- Request bodies: one builder per action, shared by preview and execute ----------------------------


def _lxc(hostname, template, storage, bridge, cores, memory_mb, disk_gb, ip, gateway, start, **extras) -> tuple[str, dict]:
    body = {
        "hostname": hostname,
        "template": template,
        "storage": storage,
        "bridge": bridge,
        "cores": cores,
        "memory_mb": memory_mb,
        "disk_gb": disk_gb,
        "ip": ip,
        "gateway": gateway or None,
        "start": start,
    }
    # Optional extras only when given: a plain request stays exactly as before.
    body.update({k: v for k, v in extras.items() if v not in (None, [], "")})
    return "/proxmox/lxc", body


def _vm(name, iso, storage, bridge, cores, memory_mb, disk_gb, template, ip, gateway) -> tuple[str, dict]:
    body: dict = {
        "name": name,
        "iso": iso,
        "storage": storage,
        "bridge": bridge,
        "cores": cores,
        "memory_mb": memory_mb,
        "disk_gb": disk_gb,
    }
    if template:
        # Only the template fields are sent, so the ISO request stays exactly as before.
        body = {**body, "iso": iso or None, "template": int(template), "ip": ip or "dhcp", "gateway": gateway or None}
    return "/proxmox/vm", body


def _options(vmid, onboot, detach_iso, delete_nic, cores, memory_mb) -> tuple[str, dict]:
    body: dict = {}
    if onboot is not None:
        body["onboot"] = onboot
    if detach_iso:
        body["detach_iso"] = True
    if delete_nic:
        body["delete_nic"] = delete_nic
    if cores:
        body["cores"] = cores
    if memory_mb:
        body["memory_mb"] = memory_mb
    return f"/proxmox/guests/{int(vmid)}/options", body


def _enroll(name, vmid, address, groups, read_user, write_user) -> tuple[str, dict]:
    body: dict = {"name": name, "vmid": int(vmid)}
    if address:
        body["address"] = address
    if groups:
        body["groups"] = [g.strip() for g in groups.split(",") if g.strip()]
    if read_user:
        body["read_user"] = read_user
    if write_user:
        body["write_user"] = write_user
    return "/enroll", body


def _power(vmid, action) -> tuple[str, dict]:
    return f"/proxmox/guests/{int(vmid)}/power", {"action": action}


class Actions:
    """The tool logic, ported from the Open WebUI tool with the dialog replaced by preview tokens."""

    def __init__(self, settings: Settings, runner: RunnerClient, tokens: TokenStore, sleep=asyncio.sleep):
        self.settings = settings
        self.runner = runner
        self.tokens = tokens
        self.sleep = sleep

    # --- Guarded Proxmox actions -------------------------------------------------------------------

    async def preview_action(self, action: str, path: str, body: dict) -> str:
        status, preview = await self.runner.call("POST", path, {**body, "dry_run": True})
        if status >= 400:
            return _result(status, preview)
        plan = preview.get("plan", {})
        token = self.tokens.issue(canonical(action, path, body), plan)
        return _dumps(
            {
                "ok": True,
                "plan": plan,
                "token": token,
                "expires_in_seconds": int(self.tokens.ttl_seconds),
                "next": (
                    "Show this plan to the user. If they want it, call "
                    f"{action} with exactly the same arguments plus this token; "
                    "the user approves that call in the Claude Code permission prompt."
                ),
            }
        )

    async def execute_action(self, action: str, path: str, body: dict, token: str) -> str:
        approved, error = self.tokens.consume(token, canonical(action, path, body))
        if approved is None:
            return _refuse(error)
        # The plan the user approved is the one previewed: refuse if the runner would now do something else.
        status, preview = await self.runner.call("POST", path, {**body, "dry_run": True})
        if status >= 400:
            return _result(status, preview)
        if preview.get("plan") != approved.result:
            return _refuse(
                "The plan changed since the preview, nothing was executed. Preview again and show the new plan.",
                plan=preview.get("plan"),
            )
        request = {**body, "dry_run": False}
        # Pin the VMID a create picked (guest actions carry it in the path).
        if isinstance(approved.result, dict) and "vmid" in approved.result and "/guests/" not in path:
            request["vmid"] = approved.result["vmid"]
        return _result(*await self.runner.call("POST", path, request))

    # --- Doc notes ------------------------------------------------------------------------------------

    @staticmethod
    def doc_body(note: str, content: str, expected_sha256: str) -> dict:
        body = {"note": note, "content": content}
        if expected_sha256:
            body["expected_sha256"] = expected_sha256
        return body

    @staticmethod
    def _diff_view(preview: dict) -> dict:
        return {k: preview.get(k) for k in ("file", "diff", "needs_diff_confirmation")}

    async def preview_doc_note(self, note: str, content: str, expected_sha256: str) -> str:
        body = self.doc_body(note, content, expected_sha256)
        # The runner validates the path and content and computes the real diff.
        status, preview = await self.runner.call("POST", "/docs/preview", {"note": note, "content": content})
        if status >= 400:
            return _result(status, preview)
        action = "update_doc_note" if expected_sha256 else "create_doc_note"
        guidelines = bool(preview.get("needs_diff_confirmation"))
        findings = secret_findings(content)
        token = self.tokens.issue(
            canonical(action, "/docs/notes", body),
            self._diff_view(preview),
            payload=body,  # the write call needs only the note and this token
            prefix=DOC_REVIEW if guidelines or findings else DOC_CLEAN,
        )
        return _dumps(
            {
                "ok": True,
                "file": preview.get("file"),
                "diff": preview.get("diff", ""),
                "guidelines": guidelines,
                "secrets_suspected": findings,
                "token": token,
                "expires_in_seconds": int(self.tokens.ttl_seconds),
                "next": (
                    ("This changes a best-practices note: show the user the WHOLE diff. " if guidelines else "")
                    + ("It looks like it holds a secret value; reference secrets by name instead. " if findings else "")
                    + f"To write it, call {action}(note, token) with this token: the content is kept with the "
                    "token, do not send it again."
                ),
            }
        )

    def stored_doc_body(self, token: str, note: str, content: str, expected_sha256: str) -> dict:
        """The body a write executes: the previewed content unless the call repeats it (then it must match)."""
        stored = self.tokens.payload(token) or {}
        return self.doc_body(
            note,
            content if content else stored.get("content", ""),
            expected_sha256 if expected_sha256 else stored.get("expected_sha256", ""),
        )

    # --- Doc batches ----------------------------------------------------------------------------------

    @staticmethod
    def _counts(diff: str) -> tuple[int, int]:
        lines = diff.splitlines()
        added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
        return added, removed

    async def preview_doc_batch(self, notes: list[dict], message: str, diff_lines: int) -> str:
        if not notes or len(notes) > MAX_BATCH:
            return _refuse(f"A batch holds 1 to {MAX_BATCH} notes.")
        items = []
        for item in notes:
            if not isinstance(item, dict) or not isinstance(item.get("note"), str) or not isinstance(item.get("content"), str):
                return _refuse("Each batch item is an object with 'note', 'content' and optional 'expected_sha256'.")
            items.append(self.doc_body(item["note"], item["content"], str(item.get("expected_sha256") or "")))
        if len({i["note"].strip() for i in items}) != len(items):
            return _refuse("The batch names the same note twice.")
        views, errors, shown = [], [], []
        for item in items:
            status, preview = await self.runner.call("POST", "/docs/preview", {"note": item["note"], "content": item["content"]})
            if status >= 400:
                errors.append({"note": item["note"], "error": preview.get("detail", preview) if isinstance(preview, dict) else preview})
                continue
            views.append(self._diff_view(preview))
            diff = preview.get("diff", "")
            added, removed = self._counts(diff)
            lines = diff.splitlines()
            shown.append(
                {
                    "file": preview.get("file"),
                    "action": "update" if "expected_sha256" in item else "create",
                    "guidelines": bool(preview.get("needs_diff_confirmation")),
                    "added": added,
                    "removed": removed,
                    "diff": "\n".join(lines[: max(0, diff_lines)]),
                    "diff_truncated": len(lines) > max(0, diff_lines),
                }
            )
        if errors:
            return _refuse("The runner refused some notes; nothing was previewed as a batch. Fix them and preview again.", errors=errors)
        guidelines = any(v.get("needs_diff_confirmation") for v in views)
        findings = {i["note"]: f for i in items if (f := secret_findings(i["content"]))}
        request = {"items": items, "message": message}
        token = self.tokens.issue(
            canonical("apply_doc_batch", "/docs/batch", request),
            views,
            payload={**request, "guidelines": guidelines},
            prefix=BATCH_REVIEW if guidelines or findings else BATCH_CLEAN,
        )
        return _dumps(
            {
                "ok": True,
                "notes": shown,
                "guidelines": guidelines,
                "secrets_suspected": findings,
                "token": token,
                "expires_in_seconds": int(self.tokens.ttl_seconds),
                "next": (
                    ("The batch changes best-practices notes: show the user their WHOLE diff. " if guidelines else "")
                    + "Summarize the batch for the user (notes created/updated, lines added/removed), then call "
                    "apply_doc_batch(token): one approval writes every note or none, in one history commit."
                ),
            }
        )

    async def apply_doc_batch(self, token: str) -> str:
        stored = self.tokens.payload(token) or {}
        request = {"items": stored.get("items"), "message": stored.get("message", "")}
        approved, error = self.tokens.consume(token, canonical("apply_doc_batch", "/docs/batch", request))
        if approved is None:
            return _refuse(error)
        changed = []
        for item, view in zip(request["items"], approved.result):
            status, preview = await self.runner.call("POST", "/docs/preview", {"note": item["note"], "content": item["content"]})
            if status >= 400:
                return _result(status, preview)
            if self._diff_view(preview) != view:
                changed.append(item["note"])
        if changed:
            return _refuse("Some notes changed since the preview; nothing was written. Preview the batch again.", changed=changed)
        chat_id = self.settings.chat_id
        if not all(v.get("needs_diff_confirmation") for v in approved.result):
            status, grant = await self.runner.call(
                "POST", "/docs/grants", {"chat_id": chat_id, "hours": self.settings.doc_grant_hours}
            )
            if status >= 400:
                return _result(status, grant)
        body = {**request, "chat_id": chat_id, "confirmed": bool(stored.get("guidelines"))}
        return _result(*await self.runner.call("POST", "/docs/batch", body))

    async def write_doc_note(self, action: str, method: str, body: dict, token: str) -> str:
        approved, error = self.tokens.consume(token, canonical(action, "/docs/notes", body))
        if approved is None:
            return _refuse(error)
        status, preview = await self.runner.call(
            "POST", "/docs/preview", {"note": body["note"], "content": body["content"]}
        )
        if status >= 400:
            return _result(status, preview)
        if self._diff_view(preview) != approved.result:
            return _refuse("The note changed since the preview, nothing was written. Preview again.")
        chat_id = self.settings.chat_id
        if preview.get("needs_diff_confirmation"):
            # Guidelines steer the assistant itself: the approved call carries the diff approval.
            body = {**body, "confirmed": True}
        else:
            status, grant = await self.runner.call(
                "POST", "/docs/grants", {"chat_id": chat_id, "hours": self.settings.doc_grant_hours}
            )
            if status >= 400:
                return _result(status, grant)
        return _result(*await self.runner.call(method, "/docs/notes", {**body, "chat_id": chat_id}))

    # --- Note moves -----------------------------------------------------------------------------------

    async def preview_moves(self, action: str, request: dict, message: str) -> str:
        status, preview = await self.runner.call("POST", "/docs/moves/preview", request)
        if status >= 400:
            return _result(status, preview)
        moves = [{"src": m["src"], "dst": m["dst"]} for m in preview.get("moves", [])]
        body = {"moves": moves, "message": message}
        view = {k: preview.get(k) for k in ("moves", "rewrites", "folders")}
        guidelines = bool(preview.get("needs_diff_confirmation"))
        token = self.tokens.issue(canonical(action, "/docs/moves", body), view, payload={**body, "guidelines": guidelines})
        return _dumps(
            {
                "ok": True,
                "moves": moves,
                "links_rewritten": [{k: r[k] for k in ("note", "links")} for r in preview.get("rewrites", [])],
                "guidelines": guidelines,
                "token": token,
                "expires_in_seconds": int(self.tokens.ttl_seconds),
                "next": (
                    "Show the user the moves and the notes whose links change, then call "
                    f"{action}(token). Nothing is deleted; everything moves in one history commit."
                ),
            }
        )

    async def execute_moves(self, action: str, token: str) -> str:
        stored = self.tokens.payload(token) or {}
        body = {"moves": stored.get("moves"), "message": stored.get("message", "")}
        approved, error = self.tokens.consume(token, canonical(action, "/docs/moves", body))
        if approved is None:
            return _refuse(error)
        status, preview = await self.runner.call("POST", "/docs/moves/preview", {"moves": body["moves"]})
        if status >= 400:
            return _result(status, preview)
        if {k: preview.get(k) for k in ("moves", "rewrites", "folders")} != approved.result:
            return _refuse("Notes changed since the preview; nothing was moved. Preview again.")
        chat_id = self.settings.chat_id
        if any(f != "buenas-practicas" for f in approved.result.get("folders") or []):
            status, grant = await self.runner.call(
                "POST", "/docs/grants", {"chat_id": chat_id, "hours": self.settings.doc_grant_hours}
            )
            if status >= 400:
                return _result(status, grant)
        request = {**body, "chat_id": chat_id, "confirmed": bool(stored.get("guidelines"))}
        return _result(*await self.runner.call("POST", "/docs/moves", request))

    # --- Plans ----------------------------------------------------------------------------------------

    async def propose_plan(self, body: dict) -> str:
        status, plan = await self.runner.call("POST", "/plans", body, self.settings.plan_check_timeout_seconds)
        if status >= 400:
            return _result(status, plan)
        summary = _plan_summary(plan)
        if plan.get("status") != "checked":
            return _dumps(summary)
        return _dumps(
            {
                **summary,
                "report": plan.get("dialog", ""),
                "hash": plan.get("hash"),
                "next": (
                    f"Show the user the full rehearsal report of plan {plan.get('id')} as it is. Call apply_plan "
                    "with this id and hash only when the user asks to apply it; never on your own initiative."
                ),
            }
        )

    async def get_plan(self, plan_id: str, fields: list[str] | None = None) -> str:
        status, plan = await self.runner.call("GET", f"/plans/{plan_id}")
        if status >= 400:
            return _result(status, plan)
        plan.pop("confirm", None)
        report = plan.pop("dialog", None)
        if plan.get("status") != "checked":
            plan.pop("hash", None)
        if report:
            plan["report"] = report
        if not fields:
            return _dumps({"ok": True, **plan})
        unknown = sorted(set(fields) - set(PLAN_FIELDS))
        if unknown:
            return _refuse(f"Unknown field(s): {', '.join(unknown)}. Known: {', '.join(PLAN_FIELDS)}.")
        derived = {"tasks_summary": _tasks_summary(plan), "tasks": _tasks(plan)}
        picked = {f: derived[f] if f in derived else plan[f] for f in fields if f in derived or f in plan}
        return _dumps({"ok": True, "id": plan.get("id", plan_id), **picked})

    async def apply_plan(self, plan_id: str, plan_hash: str) -> str:
        status, plan = await self.runner.call("GET", f"/plans/{plan_id}")
        if status >= 400:
            return _result(status, plan)
        if plan.get("status") == "superseded":
            return _refuse(
                f"Plan {plan_id} was replaced by plan {plan.get('superseded_by')}: apply that one, or propose this "
                "one again. Nothing was applied.",
                id=plan_id,
                status="superseded",
                superseded_by=plan.get("superseded_by"),
            )
        if plan.get("status") != "checked":
            return _refuse("Only a rehearsed (checked) plan can be applied.", id=plan_id, status=plan.get("status"))
        if not _same_hash(plan_hash, plan.get("hash")):
            return _refuse(
                "The hash does not match the rehearsed plan. Call get_plan, show the report and use its hash.",
                id=plan_id,
                status=plan.get("status"),
            )
        # The runner applies only the bundle whose hash the user approved.
        status, started = await self.runner.call("POST", f"/plans/{plan_id}/approve", {"hash": plan["hash"]})
        if status >= 400:
            return _result(status, started)
        return await self._wait_while(plan_id, "applying", self.settings.plan_apply_wait_seconds)

    async def _wait_while(self, plan_id: str, busy: str, seconds: float) -> str:
        """Follow a plan for a short while; a plan still `busy` after that is returned as it is, never waited on."""
        deadline = time.monotonic() + seconds
        while True:
            status, plan = await self.runner.call("GET", f"/plans/{plan_id}")
            if status >= 400:
                return _result(status, plan)
            if plan.get("status") != busy:
                return _dumps(_plan_summary(plan))
            if time.monotonic() >= deadline:
                break
            await self.sleep(min(self.settings.plan_poll_seconds, max(0.0, deadline - time.monotonic())))
        return _dumps(
            {
                "ok": True,
                "id": plan_id,
                "status": busy,
                "next": (
                    f"Still {busy}. Check it with get_plan(plan_id='{plan_id}', status_only=true) about every 30 "
                    "seconds and tell the user how it ends. If it hangs, the user can stop it with cancel_plan."
                ),
            }
        )

    async def cancel_plan(self, plan_id: str) -> str:
        status, plan = await self.runner.call("POST", f"/plans/{plan_id}/cancel")
        if status >= 400:
            return _result(status, plan)
        # The runner kills the run in the background: follow it briefly until it reports cancelled.
        return await self._wait_while(plan_id, "applying", min(15.0, self.settings.plan_apply_wait_seconds + 5))

    async def preview_rollback(self, plan_id: str) -> str:
        status, preview = await self.runner.call("GET", f"/plans/{plan_id}/rollback")
        if status >= 400:
            return _result(status, preview)
        return _dumps(
            {
                "ok": True,
                "id": plan_id,
                "report": preview.get("dialog", ""),
                "hash": preview.get("hash"),
                "next": (
                    "Show the user this list of snapshots. Call rollback_plan with this id and hash only when "
                    "the user asks to roll back."
                ),
            }
        )

    async def rollback_plan(self, plan_id: str, plan_hash: str) -> str:
        status, preview = await self.runner.call("GET", f"/plans/{plan_id}/rollback")
        if status >= 400:
            return _result(status, preview)
        if not _same_hash(plan_hash, preview.get("hash")):
            return _refuse("The hash does not match the current rollback. Call preview_rollback_plan again.")
        status, plan = await self.runner.call(
            "POST", f"/plans/{plan_id}/rollback", {"hash": preview["hash"]}, self.settings.plan_apply_timeout_seconds
        )
        if status >= 400:
            return _result(status, plan)
        return _dumps({"ok": plan.get("status") == "rolled_back", "status": plan.get("status"), "rollback": plan.get("rollback")})


def _bad_plan_id(plan_id: str) -> Optional[str]:
    if PLAN_ID.fullmatch(plan_id or ""):
        return None
    return _refuse("Invalid plan id.")


def build_server(settings: Settings, runner: RunnerClient, tokens: TokenStore, sleep=asyncio.sleep) -> MCPServer:
    actions = Actions(settings, runner, tokens, sleep)
    mcp = MCPServer("infra-brain-actions", instructions=INSTRUCTIONS)

    def tool(annotations: ToolAnnotations):
        return mcp.tool(annotations=annotations, structured_output=False)

    # --- Reads -----------------------------------------------------------------------------------------

    @tool(READ)
    async def get_proxmox_policy() -> str:
        """
        Return what may be created: pool, node, allowed LXC templates, VM templates, ISOs, storages, bridges
        and size limits. Call it before previewing a create_lxc, create_vm or set_guest_options.
        """
        return _result(*await runner.call("GET", "/proxmox/policy"))

    @tool(READ)
    async def runner_status() -> str:
        """
        What the runner is doing: its version, the plans applying right now with the targets they lock,
        the last commits of the vault history and the vault sync status. Use it to check that the runner
        responds or why a plan is refused as busy; never apply a plan just to test the runner.
        """
        return _result(*await runner.call("GET", "/status"))

    @tool(READ)
    async def vault_sync_status() -> str:
        """
        Last vault-sync run (time, result and errors per folder) and the Nextcloud conflict copies in the
        vault. Check it after writing notes the user may be editing too.
        """
        status, body = await runner.call("GET", "/status")
        if status >= 400:
            return _result(status, body)
        return _dumps({"ok": True, **(body.get("vault_sync") or {})})

    @tool(READ)
    async def vault_sync_now() -> str:
        """
        Ask vault-sync on the management VM to sync the vault now instead of on its 2-minute timer. Runner
        writes already ask for it; use this after a move the user is waiting for. Then check vault_sync_status.
        """
        return _result(*await runner.call("POST", "/vault/sync"))

    # --- create_lxc ------------------------------------------------------------------------------------

    @tool(READ)
    async def preview_create_lxc(
        hostname: str,
        template: str,
        storage: str,
        bridge: str,
        cores: int = 1,
        memory_mb: int = 1024,
        disk_gb: int = 8,
        ip: str = "dhcp",
        gateway: str = "",
        start: bool = True,
        extra_nets: Optional[list[dict]] = None,
        features: Optional[list[str]] = None,
        devices: Optional[list[dict]] = None,
        timezone: str = "",
        nameservers: Optional[list[str]] = None,
        onboot: Optional[bool] = None,
        mounts: Optional[list[str]] = None,
    ) -> str:
        """
        Dry run of create_lxc: returns the plan validated by the runner (including the VMID it will use)
        and a single-use token valid 15 minutes. Nothing is created. Show the plan to the user.
        :param hostname: Lowercase hostname, e.g. 'nginx-proxy'.
        :param template: One of the allowed LXC templates from get_proxmox_policy.
        :param storage: One of the allowed storages.
        :param bridge: One of the allowed bridges.
        :param cores: CPU cores.
        :param memory_mb: RAM in MB.
        :param disk_gb: Root disk size in GB.
        :param ip: 'dhcp' or a CIDR like 192.168.20.15/24.
        :param gateway: Gateway IP when ip is static, empty otherwise.
        :param start: Start the container after creating it. Set false when a host plan must still change it.
        :param extra_nets: More NICs, e.g. [{"bridge": "vmbr2", "ip": "192.168.50.1/24", "gateway": "", "firewall": true}] (eth1...). Bridges from the policy.
        :param features: e.g. ["nesting"]. Only those in the policy's lxc_features.
        :param devices: Device passthrough, e.g. [{"path": "/dev/net/tun"}] or [{"path": "/dev/dri/renderD128", "gid": 993}]. Only the policy's lxc_devices.
        :param timezone: e.g. 'Europe/Madrid' or 'host' (Debian templates default to UTC).
        :param nameservers: DNS servers for the container. With DHCP, dhclient overrides them: use the ib_dns role.
        :param onboot: Start with the host.
        :param mounts: Not supported (bind mounts need root@pam): the runner explains how to add them.
        """
        path, body = _lxc(
            hostname, template, storage, bridge, cores, memory_mb, disk_gb, ip, gateway, start,
            extra_nets=extra_nets, features=features, devices=devices, timezone=timezone,
            nameservers=nameservers, onboot=onboot, mounts=mounts,
        )  # fmt: skip
        return await actions.preview_action("create_lxc", path, body)

    @tool(WRITE)
    async def create_lxc(
        hostname: str,
        template: str,
        storage: str,
        bridge: str,
        token: str,
        cores: int = 1,
        memory_mb: int = 1024,
        disk_gb: int = 8,
        ip: str = "dhcp",
        gateway: str = "",
        start: bool = True,
        extra_nets: Optional[list[dict]] = None,
        features: Optional[list[str]] = None,
        devices: Optional[list[dict]] = None,
        timezone: str = "",
        nameservers: Optional[list[str]] = None,
        onboot: Optional[bool] = None,
        mounts: Optional[list[str]] = None,
    ) -> str:
        """
        Create an unprivileged LXC container in the AI pool, exactly as previewed. Call preview_create_lxc
        first and pass the same arguments plus its token; the user approves this call in the Claude Code
        permission prompt. The VMID shown in the preview is the one created.
        :param token: Token returned by preview_create_lxc for these same arguments.
        """
        path, body = _lxc(
            hostname, template, storage, bridge, cores, memory_mb, disk_gb, ip, gateway, start,
            extra_nets=extra_nets, features=features, devices=devices, timezone=timezone,
            nameservers=nameservers, onboot=onboot, mounts=mounts,
        )  # fmt: skip
        return await actions.execute_action("create_lxc", path, body, token)

    # --- create_vm -------------------------------------------------------------------------------------

    @tool(READ)
    async def preview_create_vm(
        name: str,
        iso: str = "",
        storage: str = "",
        bridge: str = "",
        cores: int = 2,
        memory_mb: int = 2048,
        disk_gb: int = 16,
        template: int = 0,
        ip: str = "",
        gateway: str = "",
    ) -> str:
        """
        Dry run of create_vm: returns the plan validated by the runner (including the VMID) and a single-use
        token valid 15 minutes. Nothing is created. Prefer a template: the VM is cloned from it and boots
        already installed, with user 'agent' holding the runner's key, the given address, onboot set and the
        disk resized; it is started right away. Use an installer ISO only for special cases (e.g. Windows):
        the user then installs the OS from the Proxmox console. Give exactly one of template or iso.
        :param name: Lowercase VM name.
        :param iso: One of the allowed ISOs from get_proxmox_policy. Empty when using a template.
        :param storage: One of the allowed storages.
        :param bridge: One of the allowed bridges.
        :param cores: CPU cores.
        :param memory_mb: RAM in MB.
        :param disk_gb: Disk size in GB (a template disk is grown to this size).
        :param template: VMID of one of the allowed vm_templates from get_proxmox_policy. 0 when using an ISO.
        :param ip: Template only: 'dhcp' (default) or a CIDR like 192.168.20.30/24.
        :param gateway: Template only: gateway IP when ip is static, empty otherwise.
        """
        path, body = _vm(name, iso, storage, bridge, cores, memory_mb, disk_gb, template, ip, gateway)
        return await actions.preview_action("create_vm", path, body)

    @tool(WRITE)
    async def create_vm(
        name: str,
        token: str,
        iso: str = "",
        storage: str = "",
        bridge: str = "",
        cores: int = 2,
        memory_mb: int = 2048,
        disk_gb: int = 16,
        template: int = 0,
        ip: str = "",
        gateway: str = "",
    ) -> str:
        """
        Create a VM in the AI pool, exactly as previewed. Call preview_create_vm first and pass the same
        arguments plus its token; the user approves this call in the Claude Code permission prompt.
        The VMID shown in the preview is the one created.
        :param token: Token returned by preview_create_vm for these same arguments.
        """
        path, body = _vm(name, iso, storage, bridge, cores, memory_mb, disk_gb, template, ip, gateway)
        return await actions.execute_action("create_vm", path, body, token)

    # --- set_guest_options -----------------------------------------------------------------------------

    @tool(READ)
    async def preview_set_guest_options(
        vmid: int,
        onboot: Optional[bool] = None,
        detach_iso: bool = False,
        delete_nic: str = "",
        cores: int = 0,
        memory_mb: int = 0,
    ) -> str:
        """
        Dry run of set_guest_options on a VM/LXC of the AI pool: returns the old and new values validated by
        the runner and a single-use token valid 15 minutes. Give only what should change; a request that
        changes nothing is refused.
        :param vmid: VMID of the guest.
        :param onboot: True or False to start (or not) the guest when the host boots; omit to leave it.
        :param detach_iso: Eject the installer ISO (VMs only).
        :param delete_nic: Network interface to remove, e.g. 'net1'. The last one cannot be removed.
        :param cores: New CPU cores, 0 to leave them.
        :param memory_mb: New RAM in MB, 0 to leave it.
        """
        path, body = _options(vmid, onboot, detach_iso, delete_nic, cores, memory_mb)
        return await actions.preview_action("set_guest_options", path, body)

    @tool(WRITE)
    async def set_guest_options(
        vmid: int,
        token: str,
        onboot: Optional[bool] = None,
        detach_iso: bool = False,
        delete_nic: str = "",
        cores: int = 0,
        memory_mb: int = 0,
    ) -> str:
        """
        Change options of a VM/LXC of the AI pool, exactly as previewed. Call preview_set_guest_options first
        and pass the same arguments plus its token; the user approves this call in the Claude Code
        permission prompt.
        :param token: Token returned by preview_set_guest_options for these same arguments.
        """
        path, body = _options(vmid, onboot, detach_iso, delete_nic, cores, memory_mb)
        return await actions.execute_action("set_guest_options", path, body, token)

    # --- enroll_guest ----------------------------------------------------------------------------------

    @tool(READ)
    async def preview_enroll_guest(
        name: str,
        vmid: int,
        address: str = "",
        groups: str = "",
        read_user: str = "",
        write_user: str = "",
    ) -> str:
        """
        Dry run of enroll_guest: returns the target the runner would add, with the guest host key fingerprint,
        and a single-use token valid 15 minutes. Show the fingerprint to the user: they can compare it with
        `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the guest console. Use it right after creating
        a guest from a template (wait until it has booted and has its address).
        :param name: Target name, e.g. 'vault'.
        :param vmid: VMID of the guest.
        :param address: IPv4 the runner connects to, or 'auto' to take the guest's address from Proxmox (LXC
                        interfaces, VM guest agent); for an LXC created by create_lxc the host key is then compared
                        with the one Proxmox logged when creating it. Required for a VM; for an LXC, omit it to read
                        it through the Proxmox host instead of its own SSH.
        :param groups: Comma-separated inventory groups, e.g. 'vms,docker'.
        :param read_user: SSH user for diagnostics; empty for the default of a new guest (agent).
        :param write_user: SSH user for plans; empty for the default of a new guest (agent on a VM, root on a new LXC).
        """
        path, body = _enroll(name, vmid, address, groups, read_user, write_user)
        return await actions.preview_action("enroll_guest", path, body)

    @tool(WRITE)
    async def enroll_guest(
        name: str,
        vmid: int,
        token: str,
        address: str = "",
        groups: str = "",
        read_user: str = "",
        write_user: str = "",
    ) -> str:
        """
        Make a guest of the AI pool a target of list_targets, diagnostics and plans, exactly as previewed.
        Call preview_enroll_guest first and pass the same arguments plus its token; the user approves this
        call in the Claude Code permission prompt.
        Next step: propose a plan applying the managed roles `ib_access` (ib_identity: agent) and `baseline`.
        :param token: Token returned by preview_enroll_guest for these same arguments.
        """
        path, body = _enroll(name, vmid, address, groups, read_user, write_user)
        return await actions.execute_action("enroll_guest", path, body, token)

    # --- power_guest -----------------------------------------------------------------------------------

    @tool(READ)
    async def preview_power_guest(vmid: int, action: str) -> str:
        """
        Dry run of power_guest: returns the guest and action validated by the runner and a single-use token
        valid 15 minutes.
        :param vmid: VMID of the guest.
        :param action: One of start, shutdown, stop, reboot.
        """
        path, body = _power(vmid, action)
        return await actions.preview_action("power_guest", path, body)

    @tool(WRITE)
    async def power_guest(vmid: int, action: str, token: str) -> str:
        """
        Start, shutdown, stop or reboot a VM/LXC of the AI pool, exactly as previewed. Call
        preview_power_guest first and pass the same arguments plus its token; the user approves this call in
        the Claude Code permission prompt.
        :param vmid: VMID of the guest.
        :param action: One of start, shutdown, stop, reboot.
        :param token: Token returned by preview_power_guest for these same arguments.
        """
        path, body = _power(vmid, action)
        return await actions.execute_action("power_guest", path, body, token)

    # --- Containers ------------------------------------------------------------------------------------

    @tool(READ)
    async def preview_restart_container(target: str, container: str) -> str:
        """
        Dry run of restarting one Docker container (docker restart) of the compose projects the runner allows
        (arr-stack, onepacerr). No VM snapshot: use this, not a plan, to restart a stack container. Returns the
        container's compose project and a token. Nothing changes here.
        :param target: Target name from list_targets, e.g. 'media'.
        :param container: Container name, from docker_ps.
        """
        return await actions.preview_action("restart_container", "/containers/restart", {"target": target, "container": container})

    @tool(WRITE)
    async def restart_container(target: str, container: str, token: str) -> str:
        """
        Restart the container previewed by preview_restart_container, with the same arguments plus its token.
        The user approves this call in the Claude Code permission prompt; the runner logs every restart.
        :param target: Target name, as previewed.
        :param container: Container name, as previewed.
        :param token: Token returned by preview_restart_container for these same arguments.
        """
        body = {"target": target, "container": container}
        return await actions.execute_action("restart_container", "/containers/restart", body, token)

    # --- Doc notes -------------------------------------------------------------------------------------

    @tool(READ)
    async def preview_doc_note(note: str, content: str, expected_sha256: str = "") -> str:
        """
        Dry run of a vault note write (.md or .canvas): returns the diff computed by the runner, whether it is
        a best-practices (guidelines) change, and a single-use token valid 15 minutes that keeps the content.
        Nothing is written. For a NEW note leave expected_sha256 empty and then call create_doc_note(note,
        token); to replace an EXISTING note pass the sha256 returned by read_note and then call
        update_doc_note(note, token). Do not send the content again. Use Obsidian markdown (YAML frontmatter,
        [[wikilinks]]) or JSON Canvas with 'nodes' and 'edges'. A guidelines change (buenas-practicas/) steers
        the assistant itself: show the user the whole diff before writing it. For several notes use
        preview_doc_batch instead: one token and one approval for all of them.
        :param note: Vault-relative path starting with its folder, e.g. 'documentacion/servers/pve-node1.md'.
        :param content: Full content of the note (not a diff).
        :param expected_sha256: sha256 returned by read_note when updating an existing note; empty for a new one.
        """
        return await actions.preview_doc_note(note, content, expected_sha256)

    @tool(WRITE)
    async def create_doc_note(note: str, token: str, content: str = "") -> str:
        """
        Create a NEW note (.md or .canvas) in the vault, exactly as previewed. Fails if it already exists.
        Call preview_doc_note first and pass the same note plus its token; the content is kept with the token.
        Notes under documentacion/ without secrets are approved automatically; others ask the user.
        :param note: Vault-relative path starting with its folder, e.g. 'documentacion/servers/pve-node1.md'.
        :param token: Token returned by preview_doc_note for this note.
        :param content: Leave empty (the previewed content is used). If given it must be the previewed content.
        """
        body = actions.stored_doc_body(token, note, content, "")
        return await actions.write_doc_note("create_doc_note", "POST", body, token)

    @tool(WRITE)
    async def update_doc_note(note: str, token: str, expected_sha256: str = "", content: str = "") -> str:
        """
        Replace the content of an EXISTING vault note (.md or .canvas), exactly as previewed. First read it
        with read_note and pass its sha256 to preview_doc_note; if the note changed since then the update is
        rejected: read it again and merge. Pass the note and the token; content and sha256 are kept with it.
        :param note: Vault-relative path starting with its folder, e.g. 'documentacion/servers/pve-node1.md'.
        :param token: Token returned by preview_doc_note for this note.
        :param expected_sha256: Leave empty (the previewed one is used). If given it must match the preview.
        :param content: Leave empty (the previewed content is used). If given it must be the previewed content.
        """
        body = actions.stored_doc_body(token, note, content, expected_sha256)
        if not body.get("expected_sha256"):
            return _refuse("expected_sha256 is required to update a note: preview it with the sha256 from read_note.")
        return await actions.write_doc_note("update_doc_note", "PUT", body, token)

    @tool(READ)
    async def preview_doc_batch(notes: list[dict], message: str = "", diff_lines: int = 40) -> str:
        """
        Dry run of writing several vault notes at once (up to 100): one runner diff per note, ONE token valid
        15 minutes that keeps every content, and a per-note summary (create/update, lines added/removed, the
        first diff_lines lines of its diff). Nothing is written. Then call apply_doc_batch(token): a single
        approval writes every note or none, as one commit of the vault history. Use it whenever you write
        more than one note (a reorganization, a change note plus the machine sheets it touches).
        :param notes: List of {"note": "<vault path>", "content": "<full content>", "expected_sha256": "<sha256 from read_note, only for an existing note>"}.
        :param message: One line for the history commit, e.g. 'docs: migrate jellyfin to LXC'.
        :param diff_lines: Diff lines shown per note (0 for counts only).
        """
        return await actions.preview_doc_batch(notes, message, diff_lines)

    @tool(WRITE)
    async def apply_doc_batch(token: str) -> str:
        """
        Write the batch previewed by preview_doc_batch, exactly as previewed: every note or none, in one
        history commit. Refused if any note changed since the preview. Batches of documentation notes without
        secrets are approved automatically; a batch touching buenas-practicas/ asks the user.
        :param token: Token returned by preview_doc_batch.
        """
        return await actions.apply_doc_batch(token)

    # --- Yolo ------------------------------------------------------------------------------------------

    @tool(READ)
    async def yolo_status() -> str:
        """
        Whether the user switched Yolo mode on (with ib-yolo on the management VM), for which targets and for how
        long. You cannot switch it on: never ask the user to run ib-yolo for you unless they asked for Yolo.
        """
        return _result(*await runner.call("GET", "/yolo"))

    @tool(WRITE)
    async def yolo_exec(target: str, command: str) -> str:
        """
        Only while the user has Yolo mode on for this target: run a shell command on it as root (bash -c),
        for what the other tools cannot do. Refused otherwise. Every command is logged and noted in the vault;
        the first one snapshots the guest. Never: reboot the Proxmox host, delete snapshots or backups, touch
        the Yolo state or log, or send secrets out of the home lab. Prefer plans for anything repeatable.
        :param target: Target name (or VMID) inside the Yolo scope.
        :param command: The bash command.
        """
        return _result(*await runner.call("POST", "/yolo/exec", {"target": target, "command": command}, 320))

    @tool(WRITE)
    async def yolo_write_file(target: str, path: str, content: str) -> str:
        """
        Only while the user has Yolo mode on for this target: write a whole file as root (mode 0644, parent
        directories created). Refused otherwise. Logged and noted in the vault like yolo_exec.
        :param target: Target name (or VMID) inside the Yolo scope.
        :param path: Absolute path on the target.
        :param content: Full file content.
        """
        return _result(*await runner.call("POST", "/yolo/write", {"target": target, "path": path, "content": content}))

    # --- Note moves and archive ------------------------------------------------------------------------

    @tool(READ)
    async def preview_move_notes(moves: list[dict], message: str = "") -> str:
        """
        Dry run of moving or renaming vault notes (up to 100): checks every move (source exists, destination
        free, no destination name shared with another note, since [[name]] links resolve by name) and lists
        every note whose links would be rewritten. Returns one token valid 15 minutes. Nothing changes.
        Then call move_notes(token).
        :param moves: List of {"src": "<vault path>", "dst": "<new vault path>"}, e.g. [{"src": "documentacion/maquinas/1001.md", "dst": "documentacion/maquinas/1001 - jellyfin.md"}].
        :param message: One line for the history commit.
        """
        if not moves or not all(isinstance(m, dict) and isinstance(m.get("src"), str) and isinstance(m.get("dst"), str) for m in moves):
            return _refuse("moves is a list of {\"src\", \"dst\"} vault paths.")
        request = {"moves": [{"src": m["src"], "dst": m["dst"]} for m in moves]}
        return await actions.preview_moves("move_notes", request, message)

    @tool(WRITE)
    async def move_notes(token: str) -> str:
        """
        Move or rename the notes previewed by preview_move_notes and rewrite every [[link]] and canvas file
        reference to them ([[x]], [[x|alias]], [[x#heading]], ![[x]], [[folder/x]]): all or nothing, one
        history commit, nothing deleted. Markdown links [text](x.md) are not rewritten. The user approves it.
        :param token: Token returned by preview_move_notes.
        """
        return await actions.execute_moves("move_notes", token)

    @tool(READ)
    async def preview_archive_notes(notes: list[str], message: str = "") -> str:
        """
        Dry run of archiving notes: each goes to documentacion/archivo/<today>/<its original path>, never
        deleted, with the links to it rewritten. Returns the destinations and one token. Then call
        archive_notes(token).
        :param notes: Vault paths of the notes to archive.
        :param message: One line for the history commit.
        """
        if not notes or not all(isinstance(n, str) for n in notes):
            return _refuse("notes is a list of vault paths.")
        return await actions.preview_moves("archive_notes", {"archive": notes}, message)

    @tool(WRITE)
    async def archive_notes(token: str) -> str:
        """
        Archive the notes previewed by preview_archive_notes: move them to documentacion/archivo/<date>/, all
        or nothing, one history commit, nothing deleted. The user approves it.
        :param token: Token returned by preview_archive_notes.
        """
        return await actions.execute_moves("archive_notes", token)

    # --- Ansible plans ---------------------------------------------------------------------------------

    @tool(READ)
    async def propose_plan(
        title: str,
        playbook: str = "",
        files_json: str = "{}",
        doc_note: str = "",
        doc_content: str = "",
        phase: str = "",
        revises: str = "",
        health_checks_json: str = "[]",
        patch: str = "",
        doc_mode: str = "auto",
        doc_on_failure: bool = False,
    ) -> str:
        """
        Propose an Ansible playbook. The runner rehearses it (--check --diff) and returns its full rehearsal
        report and hash: show the report to the user as it is. Nothing is applied here: when the user says to
        apply it, call apply_plan with the returned id and hash. Never call apply_plan on your own initiative.
        Investigate first with the read tools and follow read_guidelines. Pin container images only to a tag
        confirmed with image_tags/image_digest, never to a version from memory. Write the documentation note
        for the change in the same plan. Never put secret values in the plan: reference
        {{ secret_<name> }} (the runner generates and encrypts it) on tasks with no_log: true and diff: false.
        Not allowed: lookups, local_action, delegate_to the runner, connection/ansible_* variables,
        check_mode: false, absolute src paths. The rehearsal changes nothing, so a task that needs an earlier
        one (start a service whose package an earlier task installs) fails in it: guard only those tasks with
        `when: not ansible_check_mode`; the report lists them as skipped. If the user rejects it, ask what to
        change and propose a new version with revises=<previous id>; for a small change send only `patch`
        (a unified diff over the previous playbook) instead of the whole playbook again. Proposing with
        revises invalidates the previous plan.
        :param title: Short title, e.g. 'Deploy Vaultwarden on media'.
        :param playbook: The playbook YAML (a list of plays). hosts must be targets from list_targets. Empty with patch.
        :param files_json: JSON object {"files/<name>": "<content>"} with templates/files the playbook uses.
        :param doc_note: Documentation note to write after a successful apply, e.g. 'documentacion/services/vaultwarden.md'.
        :param doc_content: Full content of that note.
        :param phase: Required when a play targets the Proxmox host: 'n/m', e.g. '1/3'.
        :param revises: Id of the plan this one replaces, if any.
        :param health_checks_json: JSON list of {"target", "port", "path", "expect_status", "host"} checked after apply; "host" is one of the target's own IPv4 addresses when the service is not on 127.0.0.1.
        :param patch: Unified diff (---/+++/@@ hunks) over the playbook of plan `revises`. Its files are kept unless files_json gives new ones.
        :param doc_mode: auto (create, or replace the note seen at the rehearsal), create, update, or append_section (add doc_content at the end of the note, e.g. one line of its Historial, without resending the note).
        :param doc_on_failure: Also write the note if the apply fails, times out or is cancelled.
        """
        try:
            files = json.loads(files_json or "{}")
            checks = json.loads(health_checks_json or "[]")
        except json.JSONDecodeError as exc:
            return _refuse(f"files_json/health_checks_json must be valid JSON: {exc}")
        body = {
            "title": title,
            "playbook": playbook,
            "files": files,
            "doc_note": doc_note or None,
            "doc_content": doc_content or None,
            "phase": phase or None,
            "revises": revises or None,
            "health_checks": checks,
        }
        # New options only when used: the request for an ordinary plan stays exactly as before.
        if patch:
            body["patch"] = patch
        if doc_mode != "auto":
            body["doc_mode"] = doc_mode
        if doc_on_failure:
            body["doc_on_failure"] = True
        return await actions.propose_plan(body)

    @tool(READ)
    async def get_plan(plan_id: str, status_only: bool = False, fields: Optional[list[str]] = None) -> str:
        """
        Return a plan: by default its full report (rehearsal, apply, health checks, snapshots) and its hash
        while it is rehearsed (checked) and can still be applied. To follow a plan that is applying use
        status_only=true (status, error, failure and a per-status task count with the failed tasks): it is a
        few hundred bytes instead of the whole report. Task output (stdout/stderr) is in field 'tasks' for
        debug tasks and tasks with `vars: {ib_show_output: true}` or tag ib_show_output.
        :param plan_id: Plan id returned by propose_plan.
        :param status_only: Only status, error, failure and tasks_summary.
        :param fields: Only these fields, e.g. ["status", "tasks"]. Ignored when status_only is true.
        """
        picked = list(STATUS_FIELDS) if status_only else fields
        return _bad_plan_id(plan_id) or await actions.get_plan(plan_id, picked)

    @tool(WRITE)
    async def apply_plan(plan_id: str, hash: str) -> str:
        """
        Apply a rehearsed plan, exactly as rehearsed. Only call it when the user asks to apply that plan,
        after they saw its report. The user approves this call in the Claude Code permission prompt, which
        shows the plan id and hash. Refused unless the plan is checked, recent, not replaced by a newer plan,
        and the hash is the runner's. Returns within seconds: a plan still applying comes back with status
        'applying'; follow it with get_plan(plan_id, status_only=true).
        :param plan_id: Plan id returned by propose_plan.
        :param hash: Plan hash returned by propose_plan or get_plan.
        """
        return _bad_plan_id(plan_id) or await actions.apply_plan(plan_id, hash)

    @tool(WRITE)
    async def cancel_plan(plan_id: str) -> str:
        """
        Stop a plan. A plan that is applying is killed together with its SSH sessions and ends 'cancelled'
        (whatever it already changed stays changed: check the targets); a rehearsed plan can no longer be
        applied. Only when the user asks to stop it, or a run hangs and the user agrees.
        :param plan_id: Plan id returned by propose_plan.
        """
        return _bad_plan_id(plan_id) or await actions.cancel_plan(plan_id)

    @tool(READ)
    async def preview_rollback_plan(plan_id: str) -> str:
        """
        Show what rolling back an applied or failed plan would do: the snapshots taken right before it, and
        the hash rollback_plan needs. Nothing changes here.
        :param plan_id: Plan id returned by propose_plan.
        """
        return _bad_plan_id(plan_id) or await actions.preview_rollback(plan_id)

    @tool(WRITE)
    async def rollback_plan(plan_id: str, hash: str) -> str:
        """
        Roll the guests of an applied or failed plan back to the snapshots taken right before it.
        Everything changed on those guests since then is lost; the Proxmox host is never rolled back.
        Call preview_rollback_plan first and show its list to the user; the user approves this call in the
        Claude Code permission prompt.
        :param plan_id: Plan id returned by propose_plan.
        :param hash: Rollback hash returned by preview_rollback_plan.
        """
        return _bad_plan_id(plan_id) or await actions.rollback_plan(plan_id, hash)

    return mcp
