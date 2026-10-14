"""Proxmox write actions, constrained by the runner Policy.

The Proxmox token is the hard boundary (pool-scoped ACL, NoAccess on the
management VM). This module is the second fence: it only builds configs from
allowlisted values and only touches guests that are members of the AI pool.
"""

from typing import Any, Protocol

from proxmoxer import ProxmoxAPI

from ..core.config import Policy, Settings
from .schemas import CreateLxc, CreateVm, PowerAction


class PolicyViolation(Exception):
    pass


class GuestNotInPool(PolicyViolation):
    pass


class ProxmoxWriter(Protocol):
    @property
    def api(self) -> ProxmoxAPI:
        return self._api

    def pool_guests(self, pool: str) -> list[dict[str, Any]]: ...
    def create_lxc(self, node: str, params: dict[str, Any]) -> str: ...
    def create_vm(self, node: str, params: dict[str, Any]) -> str: ...
    def power(self, node: str, kind: str, vmid: int, action: str) -> str: ...


class ProxmoxApiWriter:
    def __init__(self, settings: Settings):
        self._api = ProxmoxAPI(
            settings.pve_host,
            user=settings.pve_user,
            token_name=settings.pve_token_name,
            token_value=settings.pve_token_value,
            verify_ssl=settings.pve_verify_ssl,
        )

    @property
    def api(self) -> ProxmoxAPI:
        return self._api

    def pool_guests(self, pool: str) -> list[dict[str, Any]]:
        # GET /pools?poolid= (GET /pools/{poolid} is deprecated since PVE 8.1).
        result = self._api.pools.get(poolid=pool)
        entry = result[0] if isinstance(result, list) and result else result
        members = entry.get("members", []) if isinstance(entry, dict) else []
        return [m for m in members if m.get("type") in ("qemu", "lxc")]

    def create_lxc(self, node: str, params: dict[str, Any]) -> str:
        return self._api.nodes(node).lxc.post(**params)

    def create_vm(self, node: str, params: dict[str, Any]) -> str:
        return self._api.nodes(node).qemu.post(**params)

    def power(self, node: str, kind: str, vmid: int, action: str) -> str:
        return getattr(self._api.nodes(node), kind)(vmid).status(action).post()


class ActionService:
    def __init__(self, policy: Policy, writer: ProxmoxWriter):
        self._policy = policy
        self._writer = writer

    def describe_policy(self) -> dict[str, Any]:
        p = self._policy
        return {
            "pool": p.pool,
            "node": p.node,
            "vmid_range": [p.vmid_min, p.vmid_max],
            "lxc_templates": list(p.lxc_templates),
            "isos": list(p.isos),
            "storages": list(p.storages),
            "bridges": list(p.bridges),
            "max_cores": p.max_cores,
            "max_memory_mb": p.max_memory_mb,
            "max_disk_gb": p.max_disk_gb,
        }

    def guests(self) -> list[dict[str, Any]]:
        return self._writer.pool_guests(self._policy.pool)

    def _check_sizing(self, req) -> None:
        p = self._policy
        if not p.node:
            raise PolicyViolation("PVE_NODE is not configured")
        checks = [
            (req.cores <= p.max_cores, f"cores must be <= {p.max_cores}"),
            (req.memory_mb <= p.max_memory_mb, f"memory_mb must be <= {p.max_memory_mb}"),
            (req.disk_gb <= p.max_disk_gb, f"disk_gb must be <= {p.max_disk_gb}"),
            (req.storage in p.storages, f"storage must be one of {list(p.storages)}"),
            (req.bridge in p.bridges, f"bridge must be one of {list(p.bridges)}"),
        ]
        errors = [msg for ok, msg in checks if not ok]
        if errors:
            raise PolicyViolation("; ".join(errors))

    def _vmid(self, requested: int | None) -> int:
        """Use the VMID approved in the dry-run plan, or pick the first free one in the AI range."""
        used = {int(g["vmid"]) for g in self.guests() if "vmid" in g}
        if requested is not None:
            p = self._policy
            if not p.vmid_min <= requested <= p.vmid_max or requested in p.protected_vmids or requested in used:
                raise PolicyViolation(f"vmid {requested} is not a free VMID in {p.vmid_min}..{p.vmid_max}")
            return requested
        for vmid in range(self._policy.vmid_min, self._policy.vmid_max + 1):
            if vmid not in used and vmid not in self._policy.protected_vmids:
                return vmid
        raise PolicyViolation("No free VMID left in the AI range")

    def create_lxc(self, req: CreateLxc) -> dict[str, Any]:
        self._check_sizing(req)
        if req.template not in self._policy.lxc_templates:
            raise PolicyViolation(f"template must be one of {list(self._policy.lxc_templates)}")
        net = f"name=eth0,bridge={req.bridge},ip={req.ip}"
        if req.gateway:
            net += f",gw={req.gateway}"
        params = {
            "vmid": self._vmid(req.vmid),
            "hostname": req.hostname,
            "ostemplate": req.template,
            "cores": req.cores,
            "memory": req.memory_mb,
            "swap": 512,
            "rootfs": f"{req.storage}:{req.disk_gb}",
            "net0": net,
            "unprivileged": 1,
            "pool": self._policy.pool,
            "start": int(req.start),
        }
        return self._run("create_lxc", params, req.dry_run, lambda: self._writer.create_lxc(self._policy.node, params))

    def create_vm(self, req: CreateVm) -> dict[str, Any]:
        self._check_sizing(req)
        if req.iso not in self._policy.isos:
            raise PolicyViolation(f"iso must be one of {list(self._policy.isos)}")
        params = {
            "vmid": self._vmid(req.vmid),
            "name": req.name,
            "cores": req.cores,
            "memory": req.memory_mb,
            "ostype": "l26",
            "scsihw": "virtio-scsi-single",
            "scsi0": f"{req.storage}:{req.disk_gb}",
            "ide2": f"{req.iso},media=cdrom",
            "net0": f"virtio,bridge={req.bridge}",
            "boot": "order=scsi0;ide2",
            "agent": "1",
            "pool": self._policy.pool,
        }
        return self._run("create_vm", params, req.dry_run, lambda: self._writer.create_vm(self._policy.node, params))

    def power(self, vmid: int, req: PowerAction) -> dict[str, Any]:
        if vmid in self._policy.protected_vmids:
            raise GuestNotInPool(f"Guest {vmid} is protected")
        guest = next((g for g in self.guests() if int(g.get("vmid", -1)) == vmid), None)
        if guest is None:
            raise GuestNotInPool(f"Guest {vmid} is not in pool {self._policy.pool}")
        plan = {"vmid": vmid, "name": guest.get("name"), "type": guest["type"], "node": guest["node"], "action": req.action}
        return self._run(
            "power", plan, req.dry_run, lambda: self._writer.power(guest["node"], guest["type"], vmid, req.action)
        )

    @staticmethod
    def _run(operation: str, plan: dict[str, Any], dry_run: bool, execute) -> dict[str, Any]:
        if dry_run:
            return {"operation": operation, "dry_run": True, "plan": plan}
        return {"operation": operation, "dry_run": False, "plan": plan, "upid": execute()}
