"""Proxmox write actions, constrained by the runner Policy.

The Proxmox token is the hard boundary (pool-scoped ACL, NoAccess on the
management VM). This module is the second fence: it only builds configs from
allowlisted values and only touches guests that are members of the AI pool.
"""

import time
import urllib.parse
from typing import Any, Callable, Protocol

from proxmoxer import ProxmoxAPI
from proxmoxer.core import ResourceException

from ..core.config import Policy, Settings
from .schemas import CreateLxc, CreateVm, GuestOptions, PowerAction

# Ejecting the installer keeps the (empty) CD-ROM drive, as the Proxmox UI does.
EMPTY_CDROM = "none,media=cdrom"
CLONE_TIMEOUT_SECONDS = 600
DESTROY_TIMEOUT_SECONDS = 120


class PolicyViolation(Exception):
    pass


class GuestNotInPool(PolicyViolation):
    pass


class StepFailed(Exception):
    """A create step failed after Proxmox was called; detail says which step and what was cleaned up."""

    def __init__(self, detail: dict[str, Any]):
        super().__init__(detail["step"])
        self.detail = detail


def _proxmox_message(exc: Exception) -> str:
    # Proxmox's own answer is safe to show; other errors (connections, URLs) stay in the runner log.
    if isinstance(exc, ResourceException):
        return str(exc)[:500]
    return f"{type(exc).__name__} (see the runner log)"


class ProxmoxWriter(Protocol):
    @property
    def api(self) -> ProxmoxAPI:
        return self._api

    def pool_guests(self, pool: str) -> list[dict[str, Any]]: ...
    def create_lxc(self, node: str, params: dict[str, Any]) -> str: ...
    def create_vm(self, node: str, params: dict[str, Any]) -> str: ...
    def power(self, node: str, kind: str, vmid: int, action: str) -> str: ...
    def get_config(self, node: str, kind: str, vmid: int) -> dict[str, Any]: ...
    def set_config(self, node: str, kind: str, vmid: int, params: dict[str, Any], delete: list[str]) -> Any: ...
    def clone_vm(self, node: str, template: int, params: dict[str, Any]) -> str: ...
    def wait_task(self, node: str, upid: str, timeout: float) -> None: ...
    def resize_disk(self, node: str, vmid: int, disk: str, size: str) -> Any: ...
    def destroy_vm(self, node: str, vmid: int) -> str: ...


class TaskFailed(Exception):
    pass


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

    def get_config(self, node: str, kind: str, vmid: int) -> dict[str, Any]:
        return getattr(self._api.nodes(node), kind)(vmid).config.get()

    def set_config(self, node: str, kind: str, vmid: int, params: dict[str, Any], delete: list[str]) -> Any:
        # PUT applies the change synchronously (POST on qemu would return a task instead).
        extra = {"delete": ",".join(delete)} if delete else {}
        return getattr(self._api.nodes(node), kind)(vmid).config.put(**params, **extra)

    def clone_vm(self, node: str, template: int, params: dict[str, Any]) -> str:
        return self._api.nodes(node).qemu(template).clone.post(**params)

    def wait_task(self, node: str, upid: str, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self._api.nodes(node).tasks(upid).status.get()
            if status.get("status") == "stopped":
                if status.get("exitstatus") != "OK":
                    raise TaskFailed(f"Task {upid} failed: {status.get('exitstatus')}")
                return
            time.sleep(2)
        raise TaskFailed(f"Task {upid} did not finish in {timeout:.0f}s")

    def resize_disk(self, node: str, vmid: int, disk: str, size: str) -> Any:
        return self._api.nodes(node).qemu(vmid).resize.put(disk=disk, size=size)

    def destroy_vm(self, node: str, vmid: int) -> str:
        return self._api.nodes(node).qemu(vmid).delete(purge=1)


def _as_int(value: Any) -> int | None:
    """Config values come back as int or str; memory may also be a property string such as 'current=2048'."""
    if value is None:
        return None
    text = str(value)
    if "current=" in text:
        text = text.split("current=", 1)[1]
    digits = text.split(",", 1)[0]
    return int(digits) if digits.isdigit() else None


class ActionService:
    def __init__(self, policy: Policy, writer: ProxmoxWriter, ssh_public_key: Callable[[], str] | None = None):
        self._policy = policy
        self._writer = writer
        # Runner write key injected into cloned guests through cloud-init (wired by main.py).
        self._ssh_public_key = ssh_public_key

    def describe_policy(self) -> dict[str, Any]:
        p = self._policy
        return {
            "pool": p.pool,
            "node": p.node,
            "vmid_range": [p.vmid_min, p.vmid_max],
            "lxc_templates": list(p.lxc_templates),
            "isos": list(p.isos),
            "vm_templates": list(p.vm_templates),
            "storages": list(p.storages),
            "bridges": list(p.bridges),
            "max_cores": p.max_cores,
            "max_memory_mb": p.max_memory_mb,
            "max_disk_gb": p.max_disk_gb,
            "lxc_features": list(p.lxc_features),
            "lxc_devices": list(p.lxc_devices),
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
        params |= self._lxc_extras(req)
        key = self._ssh_public_key().strip() if self._ssh_public_key else ""
        if key:
            # root's key, so the container can be enrolled over its own SSH (ib_connection: ssh).
            params["ssh-public-keys"] = key
        result = self._run("create_lxc", params, req.dry_run, lambda: self._writer.create_lxc(self._policy.node, params))
        result["notes"] = [
            "No root password is set: log in with `pct enter <vmid>` on the Proxmox host, or over SSH with the "
            "runner's key once it is enrolled. Set one yourself with `pct exec <vmid> -- passwd` if you need it."
        ]
        return result

    def _lxc_extras(self, req: CreateLxc) -> dict[str, Any]:
        """The optional create_lxc settings, each checked against the policy, as Proxmox parameters."""
        p = self._policy
        errors, extra = [], {}
        if req.mounts:
            errors.append(
                "mounts are not supported: Proxmox lets only root@pam set bind mounts, not the runner's API token. "
                "Add them with a phased host plan (pct set <vmid> -mp0 ...) after creating the container."
            )
        for i, nic in enumerate(req.extra_nets, start=1):
            if nic.bridge not in p.bridges:
                errors.append(f"extra_nets[{i - 1}]: bridge {nic.bridge} is not allowed (ALLOWED_BRIDGES: {list(p.bridges)})")
            value = f"name=eth{i},bridge={nic.bridge},ip={nic.ip}" + (f",gw={nic.gateway}" if nic.gateway else "")
            extra[f"net{i}"] = value + (",firewall=1" if nic.firewall else "")
        bad = sorted(set(req.features) - set(p.lxc_features))
        if bad:
            errors.append(f"features {bad} are not allowed (LXC_ALLOWED_FEATURES: {list(p.lxc_features) or 'none'})")
        elif req.features:
            extra["features"] = ",".join(f"{f}=1" for f in sorted(set(req.features)))
        for i, dev in enumerate(req.devices):
            if dev.path not in p.lxc_devices:
                errors.append(f"device {dev.path} is not allowed (LXC_ALLOWED_DEVICES: {list(p.lxc_devices) or 'none'})")
                continue
            extra[f"dev{i}"] = dev.path + (f",gid={dev.gid}" if dev.gid is not None else "") + (f",mode={dev.mode}" if dev.mode else "")
        if errors:
            raise PolicyViolation("; ".join(errors))
        if req.timezone:
            extra["timezone"] = req.timezone
        if req.nameservers:
            extra["nameserver"] = " ".join(req.nameservers)
        if req.onboot is not None:
            extra["onboot"] = int(req.onboot)
        return extra

    def create_vm(self, req: CreateVm) -> dict[str, Any]:
        self._check_sizing(req)
        if req.template is not None:
            return self._clone_vm(req)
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

    def _clone_vm(self, req: CreateVm) -> dict[str, Any]:
        p = self._policy
        if req.template not in p.vm_templates:
            raise PolicyViolation(f"template must be one of {list(p.vm_templates)}")
        if self._ssh_public_key is None:
            raise PolicyViolation("Cloning from a template needs the runner write key, which is not configured")
        key = self._ssh_public_key().strip()
        if not key:
            raise PolicyViolation("The runner write key is empty")
        vmid = self._vmid(req.vmid)
        ip = req.ip or "dhcp"
        ipconfig = "ip=dhcp" if ip == "dhcp" else f"ip={ip}" + (f",gw={req.gateway}" if req.gateway else "")
        clone = {"newid": vmid, "name": req.name, "pool": p.pool, "full": 1, "storage": req.storage}
        config = {
            "cores": req.cores,
            "memory": req.memory_mb,
            "ciuser": "agent",
            # Proxmox expects the sshkeys value URL-encoded.
            "sshkeys": urllib.parse.quote(key, safe=""),
            "ipconfig0": ipconfig,
            "net0": f"virtio,bridge={req.bridge}",
            "onboot": 1,
            "agent": 1,
        }
        resize = {"disk": "scsi0", "size": f"{req.disk_gb}G"}
        plan = {
            "vmid": vmid,
            "name": req.name,
            "template": req.template,
            "node": p.node,
            "clone": clone,
            "config": config,
            "resize": resize,
            "start": req.start,
        }
        if req.dry_run:
            return {"operation": "create_vm", "dry_run": True, "plan": plan}
        node, w = p.node, self._writer
        step = "clone"
        try:
            upid = w.clone_vm(node, req.template, clone)
            w.wait_task(node, upid, CLONE_TIMEOUT_SECONDS)
            step = "config"
            w.set_config(node, "qemu", vmid, config, [])
            step = "resize"
            w.resize_disk(node, vmid, resize["disk"], resize["size"])
        except Exception as exc:
            # Only a clone this call finished is destroyed: a failed or unfinished clone is left alone.
            cleanup = self._destroy_clone(vmid) if step != "clone" else f"Nothing destroyed: check whether VM {vmid} exists"
            raise StepFailed(_failure(step, vmid, exc, cleanup)) from exc
        result = {"operation": "create_vm", "dry_run": False, "plan": plan, "upid": upid}
        if req.start:
            try:
                result["start_upid"] = w.power(node, "qemu", vmid, "start")
            except Exception as exc:
                raise StepFailed(_failure("start", vmid, exc, f"VM {vmid} is configured and kept stopped")) from exc
        return result

    def _destroy_clone(self, vmid: int) -> str:
        node, w = self._policy.node, self._writer
        try:
            w.wait_task(node, w.destroy_vm(node, vmid), DESTROY_TIMEOUT_SECONDS)
        except Exception as exc:
            return f"VM {vmid} could not be destroyed ({_proxmox_message(exc)}): remove it by hand"
        return f"VM {vmid} was destroyed"

    def _pool_guest(self, vmid: int) -> dict[str, Any]:
        if vmid in self._policy.protected_vmids:
            raise GuestNotInPool(f"Guest {vmid} is protected")
        guest = next((g for g in self.guests() if int(g.get("vmid", -1)) == vmid), None)
        if guest is None:
            raise GuestNotInPool(f"Guest {vmid} is not in pool {self._policy.pool}")
        return guest

    def set_guest_options(self, vmid: int, req: GuestOptions) -> dict[str, Any]:
        p = self._policy
        guest = self._pool_guest(vmid)
        kind, node = guest["type"], guest["node"]
        errors = []
        if req.detach_iso and kind != "qemu":
            errors.append("detach_iso is only valid for VMs")
        if req.cores is not None and req.cores > p.max_cores:
            errors.append(f"cores must be <= {p.max_cores}")
        if req.memory_mb is not None and req.memory_mb > p.max_memory_mb:
            errors.append(f"memory_mb must be <= {p.max_memory_mb}")
        if errors:
            raise PolicyViolation("; ".join(errors))

        config = self._writer.get_config(node, kind, vmid)
        changes: dict[str, list[Any]] = {}
        delete: list[str] = []
        # Absent keys hold the Proxmox defaults: onboot 0, one core on a VM (all host cores on an LXC).
        onboot = _as_int(config.get("onboot", 0))
        if req.onboot is not None and onboot != int(req.onboot):
            changes["onboot"] = [onboot, int(req.onboot)]
        if req.detach_iso:
            # Only an ISO is ejected: ide2 may also hold the cloud-init drive, which must stay.
            ide2 = str(config.get("ide2", ""))
            if ":iso/" in ide2:
                changes["ide2"] = [ide2, EMPTY_CDROM]
        cores = _as_int(config.get("cores", 1 if kind == "qemu" else None))
        if req.cores is not None and cores != req.cores:
            changes["cores"] = [cores, req.cores]
        memory = _as_int(config.get("memory"))
        if req.memory_mb is not None and memory != req.memory_mb:
            changes["memory"] = [memory, req.memory_mb]
        if req.delete_nic is not None:
            nics = [k for k in config if k.startswith("net") and k[3:].isdigit()]
            if req.delete_nic not in nics:
                raise PolicyViolation(f"Guest {vmid} has no {req.delete_nic}")
            if len(nics) == 1:
                raise PolicyViolation(f"{req.delete_nic} is the last network interface of guest {vmid}")
            delete.append(req.delete_nic)
        if not changes and not delete:
            raise PolicyViolation(f"Nothing to change on guest {vmid}: it already has these options")

        params = {key: new for key, (_, new) in changes.items()}
        plan = {"vmid": vmid, "name": guest.get("name"), "type": kind, "node": node, "changes": changes, "delete": delete}
        return self._run(
            "set_guest_options",
            plan,
            req.dry_run,
            lambda: self._writer.set_config(node, kind, vmid, params, delete),
        )

    def power(self, vmid: int, req: PowerAction) -> dict[str, Any]:
        guest = self._pool_guest(vmid)
        plan = {"vmid": vmid, "name": guest.get("name"), "type": guest["type"], "node": guest["node"], "action": req.action}
        return self._run(
            "power", plan, req.dry_run, lambda: self._writer.power(guest["node"], guest["type"], vmid, req.action)
        )

    @staticmethod
    def _run(operation: str, plan: dict[str, Any], dry_run: bool, execute) -> dict[str, Any]:
        if dry_run:
            return {"operation": operation, "dry_run": True, "plan": plan}
        return {"operation": operation, "dry_run": False, "plan": plan, "upid": execute()}


def _failure(step: str, vmid: int, exc: Exception, cleanup: str) -> dict[str, Any]:
    return {
        "error": "Proxmox API call failed",
        "step": step,
        "vmid": vmid,
        "proxmox_error": _proxmox_message(exc),
        "cleanup": cleanup,
    }
