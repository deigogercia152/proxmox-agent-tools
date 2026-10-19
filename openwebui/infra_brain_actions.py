"""
title: Infra-Brain Actions
description: Human-confirmed writes: Home Lab doc notes, Proxmox LXC/VM actions and Ansible plans.
version: 2.3.0
requirements: aiohttp
"""

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, Optional

import aiohttp
from pydantic import BaseModel, Field

EventCall = Optional[Callable[[dict], Awaitable[Any]]]
EventEmitter = Optional[Callable[[dict], Awaitable[None]]]


async def _confirm(event_call: EventCall, title: str, message: str) -> bool:
    """Ask the human in the browser. Only an explicit OK counts.

    __event_call__ returns {"error": ...} on timeout or disconnect, which is truthy,
    so anything other than `True` is treated as a refusal.
    """
    if event_call is None:
        return False
    result = await event_call({"type": "confirmation", "data": {"title": title, "message": message}})
    return result is True


def _lines(plan: dict) -> str:
    return "\n".join(f"- {key}: {value}" for key, value in plan.items())


# The confirmation dialog has no scroll: a longer diff pushes the OK button off the screen.
DIALOG_DIFF_LINES = 30
DIALOG_DIFF_CHARS = 2500


def _dialog_diff(diff: str) -> tuple[str, bool]:
    """Return the dialog text for a diff and whether it was cut (the full diff then goes to the chat)."""
    lines = diff.splitlines()
    shown, size, cut = [], 0, len(lines) > DIALOG_DIFF_LINES
    for line in lines[:DIALOG_DIFF_LINES]:
        if size + len(line) > DIALOG_DIFF_CHARS:
            # A single huge line (e.g. one-line canvas JSON) is shown cut rather than not at all.
            if not shown:
                shown.append(line[:DIALOG_DIFF_CHARS] + " …")
            cut = True
            break
        shown.append(line)
        size += len(line) + 1
    block = "```diff\n" + "\n".join(shown) + "\n```"
    if not cut:
        return block, False
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    note = (
        f"Showing the first {len(shown)} of {len(lines)} lines (+{added} / -{removed}). "
        "The full diff is attached to the reply as a source: read it before approving."
    )
    return f"{note}\n\n{block}", True


class Tools:
    class Valves(BaseModel):
        runner_url: str = Field("http://runner:8001", description="Runner base URL (internal network only).")
        runner_api_key: str = Field("", description="RUNNER_API_KEY (write scope). Never shown to the model.")
        doc_grant_hours: int = Field(8, ge=1, le=24, description="How long a chat may write docs once allowed.")
        timeout_seconds: int = Field(60, ge=5, le=600)
        plan_check_timeout_seconds: int = Field(900, ge=60, le=3600, description="Max time for a rehearsal.")
        plan_apply_timeout_seconds: int = Field(3600, ge=60, le=14400, description="Max wait for an apply.")
        plan_poll_seconds: int = Field(5, ge=1, le=60)

    def __init__(self):
        self.valves = self.Valves()

    async def _call(
        self, method: str, path: str, body: Optional[dict] = None, timeout_seconds: Optional[int] = None
    ) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.valves.runner_api_key}"}
        timeout = aiohttp.ClientTimeout(total=timeout_seconds or self.valves.timeout_seconds)
        url = self.valves.runner_url.rstrip("/") + path
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, url, json=body, headers=headers) as resp:
                try:
                    payload = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, json.JSONDecodeError):
                    payload = {"detail": await resp.text()}
                return resp.status, payload

    @staticmethod
    def _result(status: int, payload: Any) -> str:
        if status >= 400:
            detail = payload.get("detail", payload) if isinstance(payload, dict) else payload
            return json.dumps({"ok": False, "status": status, "error": detail}, ensure_ascii=False)
        return json.dumps({"ok": True, **payload}, ensure_ascii=False)

    async def _ensure_doc_grant(self, chat_id: Optional[str], event_call: EventCall) -> Optional[str]:
        """Return None when this chat may write docs, otherwise the refusal message."""
        if not chat_id:
            return "Doc writes are only available inside a chat."
        status, payload = await self._call("GET", f"/docs/grants/{chat_id}")
        if status == 200 and payload.get("expires_at"):
            return None
        hours = self.valves.doc_grant_hours
        allowed = await _confirm(
            event_call,
            "Allow documentation writes?",
            f"The assistant wants to create or edit notes in the Home Lab docs.\n"
            f"Allow it in THIS chat for the next {hours} hours?",
        )
        if not allowed:
            return "The user did not allow doc writes in this chat. Do not retry unless the user asks."
        status, payload = await self._call("POST", "/docs/grants", {"chat_id": chat_id, "hours": hours})
        return None if status == 200 else self._result(status, payload)

    async def _write_note(
        self, method: str, body: dict, chat_id: Optional[str], event_call: EventCall, emitter: EventEmitter = None
    ) -> str:
        if not chat_id:
            return "Doc writes are only available inside a chat."
        # The runner validates the path and content and computes the real diff.
        status, preview = await self._call("POST", "/docs/preview", {"note": body["note"], "content": body["content"]})
        if status >= 400:
            return self._result(status, preview)
        if preview.get("needs_diff_confirmation"):
            # Guidelines steer the assistant itself: every change is approved on its own diff.
            message, cut = _dialog_diff(preview["diff"])
            if cut:
                await self._source(emitter, f"diff {preview['file']}", f"```diff\n{preview['diff']}\n```")
            approved = await _confirm(event_call, f"Change best practice {preview['file']}?", message)
            if not approved:
                return "The user rejected this best-practices change. Do not retry unless the user asks."
            body = {**body, "confirmed": True}
        else:
            refusal = await self._ensure_doc_grant(chat_id, event_call)
            if refusal:
                return refusal
        return self._result(*await self._call(method, "/docs/notes", {**body, "chat_id": chat_id}))

    async def create_doc_note(
        self,
        note: str,
        content: str,
        __chat_id__: Optional[str] = None,
        __event_call__: EventCall = None,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Create a NEW note (.md or .canvas) in the vault. Fails if it already exists.
        Use Obsidian markdown (YAML frontmatter, [[wikilinks]]) or JSON Canvas with 'nodes' and 'edges'.
        Changes under buenas-practicas/ are shown to the user as a diff and need their approval.
        :param note: Vault-relative path starting with its folder, e.g. 'documentacion/servers/pve-node1.md'.
        :param content: Full content of the note.
        """
        return await self._write_note("POST", {"note": note, "content": content}, __chat_id__, __event_call__, __event_emitter__)

    async def update_doc_note(
        self,
        note: str,
        content: str,
        expected_sha256: str,
        __chat_id__: Optional[str] = None,
        __event_call__: EventCall = None,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Replace the content of an EXISTING vault note (.md or .canvas). First read it with read_note and pass
        its sha256; if the note changed since then the update is rejected: read it again and merge.
        Changes under buenas-practicas/ are shown to the user as a diff and need their approval.
        :param note: Vault-relative path starting with its folder, e.g. 'documentacion/servers/pve-node1.md'.
        :param content: Full new content (not a diff).
        :param expected_sha256: sha256 returned by read_note.
        """
        body = {"note": note, "content": content, "expected_sha256": expected_sha256}
        return await self._write_note("PUT", body, __chat_id__, __event_call__, __event_emitter__)

    async def get_proxmox_policy(self) -> str:
        """
        Return what may be created: pool, node, allowed LXC templates, VM templates, ISOs, storages, bridges
        and size limits. Call it before proposing a create_lxc, create_vm or set_guest_options.
        """
        return self._result(*await self._call("GET", "/proxmox/policy"))

    async def _confirmed_action(self, path: str, body: dict, title: str, event_call: EventCall) -> str:
        # Dry run first: the dialog shows the plan as validated by the runner, not the model's wording.
        status, preview = await self._call("POST", path, {**body, "dry_run": True})
        if status >= 400:
            return self._result(status, preview)
        if not await _confirm(event_call, title, _lines(preview["plan"])):
            return "The user rejected this action. Do not retry unless the user asks."
        # Execute exactly the approved plan: pin the VMID a create picked (guest actions carry it in the path).
        approved = {**body, "dry_run": False}
        if "vmid" in preview["plan"] and "/guests/" not in path:
            approved["vmid"] = preview["plan"]["vmid"]
        return self._result(*await self._call("POST", path, approved))

    async def create_lxc(
        self,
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
        __event_call__: EventCall = None,
    ) -> str:
        """
        Create an unprivileged LXC container in the AI pool. The user must confirm it in a dialog.
        :param hostname: Lowercase hostname, e.g. 'nginx-proxy'.
        :param template: One of the allowed LXC templates from get_proxmox_policy.
        :param storage: One of the allowed storages.
        :param bridge: One of the allowed bridges.
        :param cores: CPU cores.
        :param memory_mb: RAM in MB.
        :param disk_gb: Root disk size in GB.
        :param ip: 'dhcp' or a CIDR like 192.168.20.15/24.
        :param gateway: Gateway IP when ip is static, empty otherwise.
        :param start: Start the container after creating it.
        """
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
        return await self._confirmed_action("/proxmox/lxc", body, "Create LXC container?", __event_call__)

    async def create_vm(
        self,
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
        __event_call__: EventCall = None,
    ) -> str:
        """
        Create a VM in the AI pool. The user must confirm it in a dialog. Prefer a template: the VM is cloned
        from it and boots already installed, with user 'agent' holding the runner's key, the given address,
        onboot set and the disk resized; it is started right away. Use an installer ISO only for special cases
        (e.g. Windows): the user then installs the OS from the Proxmox console. Give exactly one of template or iso.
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
        body = {
            "name": name,
            "iso": iso,
            "storage": storage,
            "bridge": bridge,
            "cores": cores,
            "memory_mb": memory_mb,
            "disk_gb": disk_gb,
        }
        title = "Create VM?"
        if template:
            # Only the template fields are sent, so the ISO request stays exactly as before.
            body = {**body, "iso": iso or None, "template": int(template), "ip": ip or "dhcp", "gateway": gateway or None}
            title = f"Clone VM from template {int(template)}?"
        return await self._confirmed_action("/proxmox/vm", body, title, __event_call__)

    async def set_guest_options(
        self,
        vmid: int,
        onboot: Optional[bool] = None,
        detach_iso: bool = False,
        delete_nic: str = "",
        cores: int = 0,
        memory_mb: int = 0,
        __event_call__: EventCall = None,
    ) -> str:
        """
        Change options of a VM/LXC of the AI pool. The user must confirm the old and new values in a dialog.
        Give only what should change; a request that changes nothing is refused.
        :param vmid: VMID of the guest.
        :param onboot: True or False to start (or not) the guest when the host boots; omit to leave it.
        :param detach_iso: Eject the installer ISO (VMs only).
        :param delete_nic: Network interface to remove, e.g. 'net1'. The last one cannot be removed.
        :param cores: New CPU cores, 0 to leave them.
        :param memory_mb: New RAM in MB, 0 to leave it.
        """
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
        title = f"Change options of guest {int(vmid)}?"
        return await self._confirmed_action(f"/proxmox/guests/{int(vmid)}/options", body, title, __event_call__)

    async def enroll_guest(
        self,
        name: str,
        vmid: int,
        address: str = "",
        groups: str = "",
        read_user: str = "",
        write_user: str = "",
        __event_call__: EventCall = None,
    ) -> str:
        """
        Make a guest of the AI pool a target of list_targets, diagnostics and plans. The user must confirm
        the host key fingerprint in a dialog: tell them they can compare it with
        `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the guest console. Use it right after creating
        a guest from a template (wait until it has booted and has its address).
        Next step: propose a plan applying the managed roles `ib_access` (ib_identity: agent) and `baseline`.
        :param name: Target name, e.g. 'vault'.
        :param vmid: VMID of the guest.
        :param address: IPv4 the runner connects to. Required for a VM; for an LXC, omit it to read it
                        through the Proxmox host instead of its own SSH.
        :param groups: Comma-separated inventory groups, e.g. 'vms,docker'.
        :param read_user: SSH user for diagnostics; empty for the default of a new guest (agent).
        :param write_user: SSH user for plans; empty for the default of a new guest (agent on a VM, root on a new LXC).
        """
        body: dict = {"name": name, "vmid": int(vmid)}
        if address:
            body["address"] = address
        if groups:
            body["groups"] = [g.strip() for g in groups.split(",") if g.strip()]
        if read_user:
            body["read_user"] = read_user
        if write_user:
            body["write_user"] = write_user
        return await self._confirmed_action("/enroll", body, f"Enroll {name} ({int(vmid)}) as a target?", __event_call__)

    async def power_guest(self, vmid: int, action: str, __event_call__: EventCall = None) -> str:
        """
        Start, shutdown, stop or reboot a VM/LXC of the AI pool. The user must confirm it in a dialog.
        :param vmid: VMID of the guest.
        :param action: One of start, shutdown, stop, reboot.
        """
        title = f"{action.capitalize()} guest {vmid}?"
        return await self._confirmed_action(f"/proxmox/guests/{int(vmid)}/power", {"action": action}, title, __event_call__)

    # --- Ansible plans ----------------------------------------------------------------

    @staticmethod
    async def _status(emitter: EventEmitter, text: str, done: bool = False) -> None:
        if emitter is not None:
            await emitter({"type": "status", "data": {"description": text, "done": done}})

    @staticmethod
    async def _source(emitter: EventEmitter, name: str, content: str) -> None:
        if emitter is not None:
            await emitter(
                {
                    "type": "citation",
                    "data": {"document": [content], "metadata": [{"source": name}], "source": {"name": name}},
                }
            )

    @staticmethod
    def _plan_result(plan: dict) -> str:
        """What the model gets back: status and per-task outcome, never the secret values."""
        keep = ("id", "status", "tier", "phase", "targets", "error", "health", "doc_result", "recorded")
        summary = {k: plan[k] for k in keep if k in plan}
        run = plan.get("apply") or plan.get("check") or {}
        summary["tasks"] = [
            {k: t[k] for k in ("host", "task", "module", "status", "message") if k in t} for t in run.get("tasks", [])
        ]
        return json.dumps({"ok": plan.get("status") in ("applied", "checked"), **summary}, ensure_ascii=False)

    async def propose_plan(
        self,
        title: str,
        playbook: str,
        files_json: str = "{}",
        doc_note: str = "",
        doc_content: str = "",
        phase: str = "",
        revises: str = "",
        health_checks_json: str = "[]",
        __event_call__: EventCall = None,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Propose an Ansible playbook. The runner rehearses it (--check --diff) and the full rehearsal report is
        attached to your reply for the user to read. Nothing is applied here: when the user says to apply it,
        call apply_plan with the returned id. Never call apply_plan on your own initiative.
        Investigate first with the read tools and follow read_guidelines. Pin container images only to a tag
        confirmed with image_tags/image_digest, never to a version from memory. Write the documentation note
        for the change in the same plan. Never put secret values in the plan: reference
        {{ secret_<name> }} (the runner generates and encrypts it) on tasks with no_log: true and diff: false.
        Not allowed: lookups, local_action, delegate_to the runner, connection/ansible_* variables,
        check_mode: false, absolute src paths. The rehearsal changes nothing, so a task that needs an earlier
        one (start a service whose package an earlier task installs) fails in it: guard only those tasks with
        `when: not ansible_check_mode`; the report lists them as skipped. If the user rejects it, ask what to
        change and propose a new version with revises=<previous id>.
        :param title: Short title, e.g. 'Deploy Vaultwarden on media'.
        :param playbook: The playbook YAML (a list of plays). hosts must be targets from list_targets.
        :param files_json: JSON object {"files/<name>": "<content>"} with templates/files the playbook uses.
        :param doc_note: Documentation note to write after a successful apply, e.g. 'documentacion/services/vaultwarden.md'.
        :param doc_content: Full content of that note.
        :param phase: Required when a play targets the Proxmox host: 'n/m', e.g. '1/3'.
        :param revises: Id of the plan this one replaces, if any.
        :param health_checks_json: JSON list of {"target", "port", "path", "expect_status", "host"} checked after apply; "host" is one of the target's own IPv4 addresses when the service is not on 127.0.0.1.
        """
        try:
            files = json.loads(files_json or "{}")
            checks = json.loads(health_checks_json or "[]")
        except json.JSONDecodeError as exc:
            return json.dumps({"ok": False, "error": f"files_json/health_checks_json must be valid JSON: {exc}"})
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
        await self._status(__event_emitter__, "Rehearsing the plan (ansible-playbook --check --diff)...")
        status, plan = await self._call("POST", "/plans", body, self.valves.plan_check_timeout_seconds)
        if status >= 400:
            await self._status(__event_emitter__, "The plan was refused before the rehearsal.", done=True)
            return self._result(status, plan)
        if plan.get("status") != "checked":
            await self._status(__event_emitter__, f"Plan {plan.get('id')} is {plan.get('status')}.", done=True)
            return self._plan_result(plan)

        # The report is rendered by the runner from the rehearsal, never by the model. It goes to the
        # message sources: readable with scroll, and not sent back to the model on the next turns.
        await self._source(__event_emitter__, f"Plan {plan['id']}: {plan['title']}", plan["dialog"])
        await self._status(__event_emitter__, f"Plan {plan['id']} rehearsed. Waiting for you to review it.", done=True)
        return json.dumps(
            {
                **json.loads(self._plan_result(plan)),
                "next": (
                    f"Tell the user the full rehearsal report of plan {plan['id']} is attached below your reply. "
                    "Do not repeat it. Call apply_plan only when the user asks to apply it."
                ),
            },
            ensure_ascii=False,
        )

    async def apply_plan(self, plan_id: str, __event_call__: EventCall = None, __event_emitter__: EventEmitter = None) -> str:
        """
        Apply a rehearsed plan, exactly as rehearsed. Only call it when the user asks to apply that plan.
        The user must confirm it in a dialog showing the plan id, hash, targets and warnings.
        :param plan_id: Plan id returned by propose_plan.
        """
        status, plan = await self._call("GET", f"/plans/{plan_id}")
        if status >= 400:
            return self._result(status, plan)
        if plan.get("status") != "checked":
            return json.dumps({"ok": False, "id": plan_id, "status": plan.get("status"), "error": "Only a rehearsed (checked) plan can be applied."})

        await self._status(__event_emitter__, "Waiting for your approval...")
        if not await _confirm(__event_call__, f"Apply plan {plan['id']}?", plan["confirm"]):
            await self._call("POST", f"/plans/{plan['id']}/reject")
            await self._status(__event_emitter__, "Plan rejected.", done=True)
            return (
                f"The user rejected plan {plan['id']}. Nothing was applied. Ask what to change, then propose "
                f"a new version with revises='{plan['id']}'."
            )

        # The runner applies only the bundle whose hash the user just approved.
        status, started = await self._call("POST", f"/plans/{plan['id']}/approve", {"hash": plan["hash"]})
        if status >= 400:
            await self._status(__event_emitter__, "The runner refused the approval.", done=True)
            return self._result(status, started)
        return await self._wait_for_apply(plan["id"], __event_emitter__)

    async def _wait_for_apply(self, plan_id: str, emitter: EventEmitter) -> str:
        deadline = time.monotonic() + self.valves.plan_apply_timeout_seconds
        while time.monotonic() < deadline:
            status, plan = await self._call("GET", f"/plans/{plan_id}")
            if status >= 400:
                return self._result(status, plan)
            if plan.get("status") != "applying":
                await self._status(emitter, f"Plan {plan_id}: {plan['status']}.", done=True)
                return self._plan_result(plan)
            await self._status(emitter, f"Applying plan {plan_id}...")
            await asyncio.sleep(self.valves.plan_poll_seconds)
        await self._status(emitter, f"Plan {plan_id} is still applying.", done=True)
        return json.dumps({"ok": False, "id": plan_id, "status": "applying", "error": "Still running; check get_plan later."})

    async def get_plan(self, plan_id: str) -> str:
        """
        Return the status and full report of a plan (rehearsal, apply, health checks, snapshots).
        :param plan_id: Plan id returned by propose_plan.
        """
        status, plan = await self._call("GET", f"/plans/{plan_id}")
        if status >= 400:
            return self._result(status, plan)
        plan.pop("dialog", None)
        plan.pop("confirm", None)
        return json.dumps({"ok": True, **plan}, ensure_ascii=False)

    async def rollback_plan(self, plan_id: str, __event_call__: EventCall = None, __event_emitter__: EventEmitter = None) -> str:
        """
        Roll the guests of an applied or failed plan back to the snapshots taken right before it.
        Everything changed on those guests since then is lost; the Proxmox host is never rolled back.
        The user must confirm the list of snapshots in a dialog.
        :param plan_id: Plan id returned by propose_plan.
        """
        status, preview = await self._call("GET", f"/plans/{plan_id}/rollback")
        if status >= 400:
            return self._result(status, preview)
        if not await _confirm(__event_call__, f"Roll back plan {plan_id}?", preview["dialog"]):
            return "The user rejected the rollback. Nothing changed."
        await self._status(__event_emitter__, f"Rolling back plan {plan_id}...")
        status, plan = await self._call(
            "POST", f"/plans/{plan_id}/rollback", {"hash": preview["hash"]}, self.valves.plan_apply_timeout_seconds
        )
        await self._status(__event_emitter__, f"Plan {plan_id}: {plan.get('status', 'error')}.", done=True)
        if status >= 400:
            return self._result(status, plan)
        return json.dumps({"ok": plan["status"] == "rolled_back", "status": plan["status"], "rollback": plan.get("rollback")})
