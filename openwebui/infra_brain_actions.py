"""
title: Infra-Brain Actions
description: Human-confirmed writes: Home Lab doc notes and Proxmox LXC/VM actions.
version: 1.0.0
requirements: aiohttp
"""

import json
from typing import Any, Awaitable, Callable, Optional

import aiohttp
from pydantic import BaseModel, Field

EventCall = Optional[Callable[[dict], Awaitable[Any]]]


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


class Tools:
    class Valves(BaseModel):
        executor_url: str = Field("http://executor:8001", description="Executor base URL (internal network only).")
        executor_api_key: str = Field("", description="EXECUTOR_API_KEY. Never shown to the model.")
        doc_grant_hours: int = Field(8, ge=1, le=24, description="How long a chat may write docs once allowed.")
        timeout_seconds: int = Field(60, ge=5, le=600)

    def __init__(self):
        self.valves = self.Valves()

    async def _call(self, method: str, path: str, body: Optional[dict] = None) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.valves.executor_api_key}"}
        timeout = aiohttp.ClientTimeout(total=self.valves.timeout_seconds)
        url = self.valves.executor_url.rstrip("/") + path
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

    async def _write_note(self, method: str, body: dict, chat_id: Optional[str], event_call: EventCall) -> str:
        if not chat_id:
            return "Doc writes are only available inside a chat."
        # The executor validates the path and content and computes the real diff.
        status, preview = await self._call("POST", "/docs/preview", {"note": body["note"], "content": body["content"]})
        if status >= 400:
            return self._result(status, preview)
        if preview.get("needs_diff_confirmation"):
            # Guidelines steer the assistant itself: every change is approved on its own diff.
            approved = await _confirm(
                event_call,
                f"Change best practice {preview['file']}?",
                f"```diff\n{preview['diff']}\n```",
            )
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
    ) -> str:
        """
        Create a NEW note (.md or .canvas) in the vault. Fails if it already exists.
        Use Obsidian markdown (YAML frontmatter, [[wikilinks]]) or JSON Canvas with 'nodes' and 'edges'.
        Changes under buenas-practicas/ are shown to the user as a diff and need their approval.
        :param note: Vault-relative path starting with its folder, e.g. 'documentacion/servers/pve-node1.md'.
        :param content: Full content of the note.
        """
        return await self._write_note("POST", {"note": note, "content": content}, __chat_id__, __event_call__)

    async def update_doc_note(
        self,
        note: str,
        content: str,
        expected_sha256: str,
        __chat_id__: Optional[str] = None,
        __event_call__: EventCall = None,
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
        return await self._write_note("PUT", body, __chat_id__, __event_call__)

    async def get_proxmox_policy(self) -> str:
        """
        Return what may be created: pool, node, allowed LXC templates, ISOs, storages, bridges and size limits.
        Call it before proposing a create_lxc or create_vm.
        """
        return self._result(*await self._call("GET", "/proxmox/policy"))

    async def _confirmed_action(self, path: str, body: dict, title: str, event_call: EventCall) -> str:
        # Dry run first: the dialog shows the plan as validated by the executor, not the model's wording.
        status, preview = await self._call("POST", path, {**body, "dry_run": True})
        if status >= 400:
            return self._result(status, preview)
        if not await _confirm(event_call, title, _lines(preview["plan"])):
            return "The user rejected this action. Do not retry unless the user asks."
        # Execute exactly the approved plan: pin the VMID shown in the dialog.
        approved = {**body, "dry_run": False}
        if "vmid" in preview["plan"] and "/power" not in path:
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
        iso: str,
        storage: str,
        bridge: str,
        cores: int = 2,
        memory_mb: int = 2048,
        disk_gb: int = 16,
        __event_call__: EventCall = None,
    ) -> str:
        """
        Create a VM in the AI pool with an installer ISO attached. The user must confirm it in a dialog.
        The OS installation itself is done by the user from the Proxmox console.
        :param name: Lowercase VM name.
        :param iso: One of the allowed ISOs from get_proxmox_policy.
        :param storage: One of the allowed storages.
        :param bridge: One of the allowed bridges.
        :param cores: CPU cores.
        :param memory_mb: RAM in MB.
        :param disk_gb: Disk size in GB.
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
        return await self._confirmed_action("/proxmox/vm", body, "Create VM?", __event_call__)

    async def power_guest(self, vmid: int, action: str, __event_call__: EventCall = None) -> str:
        """
        Start, shutdown, stop or reboot a VM/LXC of the AI pool. The user must confirm it in a dialog.
        :param vmid: VMID of the guest.
        :param action: One of start, shutdown, stop, reboot.
        """
        title = f"{action.capitalize()} guest {vmid}?"
        return await self._confirmed_action(f"/proxmox/guests/{int(vmid)}/power", {"action": action}, title, __event_call__)
