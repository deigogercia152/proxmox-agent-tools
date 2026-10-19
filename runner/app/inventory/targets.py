"""Targets the runner may reach, read from the Ansible inventory of the IaC repo.

The inventory is the single list of machines for both the read catalog and the
plans. Each host declares what it is with `ib_kind`:

    host  the Proxmox node (SSH)          needs ansible_host
    vm    a QEMU VM (SSH)                 needs ansible_host, ib_vmid
    lxc   a container, reached through    needs ib_vmid, ib_via (a host target)
          the host with `pct exec`
          ... or over its own SSH with        needs ib_vmid, ansible_host, ib_connection: ssh
          `ib_connection: ssh`

Hard rule: the management VM, its addresses and any protected VMID are never a
target, whatever the inventory says.
"""

from __future__ import annotations

import re
import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KINDS = ("host", "vm", "lxc")
ENROLLED_FILE = "enrolled.yml"
# ib_read_user / ib_write_user: plain Unix names only, they end up in ssh and Ansible arguments.
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")


class InventoryError(ValueError):
    pass


class UnknownTarget(LookupError):
    pass


class ForbiddenTarget(PermissionError):
    pass


@dataclass(frozen=True)
class Target:
    name: str
    kind: str
    address: str | None
    vmid: int | None
    via: str | None
    groups: tuple[str, ...]
    # SSH users for this target; None means the runner default (RUNNER_READ_USER / RUNNER_WRITE_USER).
    read_user: str | None = None
    write_user: str | None = None
    # How the runner reaches it: "ssh" to its own address, or "pct" through its Proxmox host (LXC only).
    connection: str = "ssh"

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "vmid": self.vmid, "via": self.via, "groups": list(self.groups)}


def _walk(group: dict[str, Any] | None, name: str, inherited: dict[str, Any], path: tuple[str, ...], out: dict):
    group = group or {}
    merged = {**inherited, **(group.get("vars") or {})}
    groups = path + (name,) if name != "all" else path
    for host, host_vars in (group.get("hosts") or {}).items():
        entry = out.setdefault(host, {"vars": {}, "groups": set()})
        entry["vars"] = {**merged, **entry["vars"], **(host_vars or {})}
        entry["groups"].update(groups)
    for child, child_group in (group.get("children") or {}).items():
        _walk(child_group, child, merged, groups, out)


def _user(host: str, host_vars: dict[str, Any], key: str) -> str | None:
    if key not in host_vars:
        return None
    value = str(host_vars[key])
    if not _USER.fullmatch(value):
        raise InventoryError(f"{host}: {key} must be a plain Unix user name, got {value!r}")
    return value


def parse_inventory(data: dict[str, Any]) -> dict[str, Target]:
    """Parse a static YAML inventory (already loaded as a dict) into targets."""
    if not isinstance(data, dict) or "all" not in data:
        raise InventoryError("Inventory must be a YAML mapping with a top-level 'all' group")
    raw: dict[str, dict] = {}
    _walk(data["all"], "all", {}, (), raw)
    targets: dict[str, Target] = {}
    for name, entry in raw.items():
        v = entry["vars"]
        kind = v.get("ib_kind")
        if kind not in KINDS:
            continue  # hosts without ib_kind are plain Ansible hosts, not runner targets
        vmid = v.get("ib_vmid")
        connection = str(v.get("ib_connection", "pct" if kind == "lxc" else "ssh"))
        if connection not in ("ssh", "pct") or (connection == "pct" and kind != "lxc"):
            raise InventoryError(f"{name}: ib_connection must be 'ssh' (or 'pct' for an LXC), got {connection!r}")
        target = Target(
            name=name,
            kind=kind,
            # An LXC reached with pct exec has no address of its own: ansible_host there is its host's.
            address=str(v["ansible_host"]) if v.get("ansible_host") and connection == "ssh" else None,
            vmid=int(vmid) if vmid is not None else None,
            via=v.get("ib_via"),
            groups=tuple(sorted(entry["groups"])),
            read_user=_user(name, v, "ib_read_user"),
            write_user=_user(name, v, "ib_write_user"),
            connection=connection,
        )
        if connection == "ssh" and not target.address:
            raise InventoryError(f"{name}: ib_kind={kind} needs ansible_host" + (" with ib_connection: ssh" if kind == "lxc" else ""))
        if kind in ("vm", "lxc") and target.vmid is None:
            raise InventoryError(f"{name}: ib_kind={kind} needs ib_vmid")
        targets[name] = target
    for t in targets.values():
        if t.connection == "pct" and (t.via not in targets or targets[t.via].kind != "host"):
            raise InventoryError(f"{t.name}: ib_via must name a target with ib_kind=host")
    return targets


def _host_names(group: dict[str, Any] | None) -> set[str]:
    group = group or {}
    names = set(group.get("hosts") or {})
    for child in (group.get("children") or {}).values():
        names |= _host_names(child)
    return names


def merge_enrolled(main: dict[str, Any], enrolled: dict[str, Any] | None) -> dict[str, Any]:
    """Add the runner-owned enrolled.yml to the user's inventory. A name in both is an error, never an override."""
    if not enrolled:
        return main
    merged = copy.deepcopy(main)
    clash = _host_names(merged.get("all")) & _host_names(enrolled.get("all"))
    if clash:
        raise InventoryError(f"Defined in both inventory.yml and enrolled.yml: {', '.join(sorted(clash))}")
    children = merged.setdefault("all", {}).setdefault("children", {})
    for name, group in ((enrolled.get("all") or {}).get("children") or {}).items():
        hosts = children.setdefault(name, {}).setdefault("hosts", {}) or {}
        children[name]["hosts"] = {**hosts, **(group.get("hosts") or {})}
    return merged


class Inventory:
    def __init__(
        self,
        targets: dict[str, Target],
        protected_vmids: tuple[int, ...] = (),
        protected_addresses: tuple[str, ...] = (),
    ):
        self._targets = targets
        self._protected_vmids = set(protected_vmids)
        self._protected_addresses = set(protected_addresses)

    @classmethod
    def load(cls, path: Path, protected_vmids=(), protected_addresses=()) -> "Inventory":
        import yaml  # shipped with ansible-core

        if not path.is_file():
            raise InventoryError(f"Inventory not found: {path}")
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        # Guests enrolled from the chat live in a file the runner owns, next to the user's inventory.
        enrolled = path.parent / ENROLLED_FILE
        if enrolled.is_file():
            data = merge_enrolled(data, json.loads(enrolled.read_text(encoding="utf-8")))
        return cls(parse_inventory(data), protected_vmids, protected_addresses)

    def is_protected(self, t: Target) -> bool:
        return (t.vmid is not None and t.vmid in self._protected_vmids) or (
            t.address is not None and t.address in self._protected_addresses
        )

    def names(self) -> list[str]:
        return sorted(self._targets)

    def all(self) -> list[Target]:
        return [self._targets[n] for n in self.names()]

    def get(self, name: str) -> Target:
        """Return a reachable target, or raise UnknownTarget/ForbiddenTarget."""
        target = self._targets.get(name)
        if target is None:
            known = [t.name for t in self.all() if not self.is_protected(t)]
            raise UnknownTarget(f"Unknown target {name!r}. Known targets: {', '.join(known) or 'none'}")
        if self.is_protected(target):
            raise ForbiddenTarget(f"Target {name!r} is protected (management VM or protected VMID)")
        return target

    def address_of(self, target: Target) -> str:
        """SSH address used to reach a target: its own, or its Proxmox host for an LXC."""
        if target.connection == "pct":
            return self.get(target.via).address  # type: ignore[arg-type,return-value]
        return target.address  # type: ignore[return-value]

    def ssh_target(self, target: Target) -> Target:
        """The target whose SSH account is used: the Proxmox host for an LXC, the target itself otherwise."""
        return self.get(target.via) if target.connection == "pct" else target  # type: ignore[arg-type]
