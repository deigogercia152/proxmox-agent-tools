"""Enroll a guest of the AI pool as a runner target, after the human confirms.

The runner decides which hosts it trusts, so this is the narrowest write it has:
- only guests in the AI pool, never a protected VMID or the management address;
- the host key comes from an authenticated Proxmox channel (the QEMU guest agent, or
  the Proxmox host's ib-diag for an LXC), never from a network scan;
- the dry run shows the fingerprint, which the human compares with the guest console;
- the result lives in files the runner owns (iac/enrolled.yml, iac/known_hosts), committed
  to the IaC repo; the user's iac/inventory.yml is never rewritten.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ..catalog import ib_diag
from ..catalog.transport import Transport
from ..inventory.targets import _USER, ENROLLED_FILE, Inventory, InventoryError, merge_enrolled, parse_inventory

KNOWN_HOSTS_FILE = "known_hosts"
HOST_KEY_PATH = "/etc/ssh/ssh_host_ed25519_key.pub"
# (read, write) users of a freshly created guest: cloud-init clones get `agent`, new LXCs only root's key.
DEFAULT_USERS = {"vm": ("agent", "agent"), "lxc": ("agent", "root")}
# Ansible's implicit names and the runner's own group: never a host or an extra group name.
RESERVED = {"all", "ungrouped", "localhost", "enrolled"}
_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class EnrollError(ValueError):
    pass


@dataclass(frozen=True)
class EnrollRequest:
    name: str
    vmid: int
    # Required for a VM; for an LXC it means "reach it over its own SSH", without it the host's pct is used.
    address: str | None = None
    groups: tuple[str, ...] = ()
    read_user: str | None = None
    write_user: str | None = None
    dry_run: bool = True


def _fingerprint(text: str) -> tuple[str, str]:
    """Return (key line 'ssh-ed25519 <base64>', 'SHA256:...') or raise EnrollError."""
    parts = text.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise EnrollError("The guest did not return an ed25519 public host key")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EnrollError("The guest returned a malformed host key") from exc
    if not blob.startswith(b"\x00\x00\x00\x0bssh-ed25519") or len(blob) != 51:
        raise EnrollError("The guest returned a malformed host key")
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"ssh-ed25519 {parts[1]}", f"SHA256:{digest}"


class EnrollService:
    def __init__(
        self,
        *,
        inventory: Callable[[], Inventory],
        main_inventory: Callable[[], dict[str, Any]],
        iac_dir: Path,
        guests: Callable[[], list[dict[str, Any]]],
        read_guest_file: Callable[[str, int, str], str],
        transport: Transport,
        protected_vmids: tuple[int, ...],
        protected_addresses: tuple[str, ...],
        commit: Callable[[list[str], str], bool],
        addresses: Callable[[dict[str, Any]], list[str]] | None = None,
        creation_fingerprints: Callable[[dict[str, Any]], list[str]] | None = None,
    ):
        self._inventory = inventory
        self._main = main_inventory  # the user's iac/inventory.yml, parsed
        self._dir = iac_dir
        self._guests = guests
        self._read_guest_file = read_guest_file
        self._transport = transport
        self._protected_vmids = set(protected_vmids)
        self._protected_addresses = set(protected_addresses)
        self._commit = commit
        # address="auto": the guest's IPv4 addresses from Proxmox (LXC interfaces API, or the VM's agent).
        self._addresses = addresses
        # SHA256 host key fingerprints Proxmox printed when it created the container (vzcreate log).
        self._creation_fingerprints = creation_fingerprints

    # --- validation -----------------------------------------------------------------

    def _validate(self, req: EnrollRequest) -> None:
        if not _NAME.fullmatch(req.name):
            raise EnrollError(f"Invalid name {req.name!r}: lowercase letters, digits and '-'")
        for group in req.groups:
            if not _NAME.fullmatch(group) and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", group):
                raise EnrollError(f"Invalid group {group!r}")
        for user in (req.read_user, req.write_user):
            if user is not None and not _USER.fullmatch(user):
                raise EnrollError(f"Invalid user {user!r}: a plain Unix user name")
        if req.address is not None:
            try:
                if ipaddress.ip_address(req.address).version != 4:
                    raise ValueError
            except ValueError as exc:
                raise EnrollError(f"Invalid address {req.address!r}: an IPv4 address") from exc
            if req.address in self._protected_addresses:
                raise EnrollError(f"{req.address} is the management address")
        if req.vmid in self._protected_vmids:
            raise EnrollError(f"Guest {req.vmid} is protected")

    def _enrolled(self) -> dict[str, Any]:
        path = self._dir / ENROLLED_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"all": {"children": {}}}

    def _check_conflicts(self, req: EnrollRequest, inv: Inventory, enrolled_names: set[str]) -> None:
        if req.name in RESERVED or RESERVED & set(req.groups):
            raise EnrollError(f"Names and groups {sorted(RESERVED)} are reserved")
        groups = {g for t in inv.all() for g in t.groups}
        hosts = {t.name for t in inv.all()}
        if req.name in groups:
            raise EnrollError(f"{req.name} is a group: `hosts: {req.name}` would target the whole group")
        for group in req.groups:
            if group in hosts and group != req.name:
                raise EnrollError(f"{group} is a host: it cannot also be a group")
        for target in inv.all():
            if target.name == req.name and target.name not in enrolled_names:
                raise EnrollError(f"{req.name} is already in iac/inventory.yml; edit it there")
            if target.name != req.name and req.address and target.address == req.address:
                raise EnrollError(f"Address {req.address} is already used by {target.name}")
            if target.name != req.name and target.vmid == req.vmid:
                raise EnrollError(f"Guest {req.vmid} is already enrolled as {target.name}")

    # --- host key -------------------------------------------------------------------

    def _host_key(self, guest: dict[str, Any], via: str | None, inv: Inventory) -> str:
        if guest["type"] == "qemu":
            try:
                return self._read_guest_file(guest["node"], int(guest["vmid"]), HOST_KEY_PATH)
            except Exception as exc:  # agent not running, not installed, or no privilege
                raise EnrollError(
                    f"Could not read the host key through the QEMU guest agent ({type(exc).__name__}). "
                    "The guest needs qemu-guest-agent running (see docs/cloud-init.md)."
                ) from exc
        host = inv.get(via)  # type: ignore[arg-type]
        command = ib_diag.encode("host_key", {}, int(guest["vmid"]))
        code, out, err = self._transport.run(inv.address_of(host), command, host.read_user)
        if code != 0:
            raise EnrollError(f"Could not read the host key through {host.name}: {err.strip()[:200]}")
        return out

    # --- enroll ---------------------------------------------------------------------

    def _discover(self, guest: dict[str, Any]) -> str:
        if self._addresses is None:
            raise EnrollError("address=auto is not available here; give the guest's IPv4 address.")
        candidates = []
        for raw in self._addresses(guest):
            try:
                ip = ipaddress.ip_interface(raw).ip
            except ValueError:
                continue
            if ip.version == 4 and not ip.is_loopback and not ip.is_link_local and str(ip) not in self._protected_addresses:
                candidates.append(str(ip))
        if not candidates:
            raise EnrollError(f"Guest {guest.get('vmid')} reports no IPv4 address yet: is it running and has it got one?")
        return candidates[0]

    def enroll(self, req: EnrollRequest) -> dict[str, Any]:
        guest = next((g for g in self._guests() if int(g.get("vmid", -1)) == req.vmid), None)
        if guest is None:
            raise EnrollError(f"Guest {req.vmid} is not in the AI pool")
        discovered = req.address == "auto"
        if discovered:
            req = replace(req, address=self._discover(guest))
        self._validate(req)
        kind = "vm" if guest["type"] == "qemu" else "lxc"
        if kind == "vm" and not req.address:
            raise EnrollError("A VM needs its address (the one the runner will SSH to)")

        inv = self._inventory()
        enrolled = self._enrolled()
        enrolled_hosts = ((enrolled.get("all") or {}).get("children") or {}).get("enrolled", {}).get("hosts") or {}
        self._check_conflicts(req, inv, set(enrolled_hosts))
        hosts = [t for t in inv.all() if t.kind == "host"]
        via = next((t.name for t in hosts if t.name == guest["node"]), hosts[0].name if len(hosts) == 1 else None)
        if kind == "lxc" and via is None:
            raise EnrollError(f"No Proxmox host target matches node {guest['node']!r}")

        entry: dict[str, Any] = {"ib_kind": kind, "ib_vmid": req.vmid}
        if req.address:
            entry["ansible_host"] = req.address
            if kind == "lxc":
                entry |= {"ib_connection": "ssh", "ib_via": via}
            read_default, write_default = DEFAULT_USERS[kind]
            entry["ib_read_user"] = req.read_user or read_default
            entry["ib_write_user"] = req.write_user or write_default
        else:
            entry["ib_via"] = via

        key_line = fingerprint = None
        fingerprint_check = None
        if req.address:
            key_line, fingerprint = _fingerprint(self._host_key(guest, via, inv))
            if kind == "lxc" and self._creation_fingerprints is not None:
                logged = self._creation_fingerprints(guest)
                if logged and fingerprint not in logged:
                    raise EnrollError(
                        f"The host key at {req.address} ({fingerprint}) is not one Proxmox created for this container "
                        f"({', '.join(logged)}). Nothing was enrolled: check that address before trusting it."
                    )
                fingerprint_check = (
                    "matches the key Proxmox created for this container" if logged
                    else "no creation log to compare: compare it on the guest console"
                )

        new = self._with_entry(enrolled, req.name, entry, req.groups)
        try:  # the merged inventory must still parse before anything is written
            parse_inventory(merge_enrolled(self._main(), new))
        except InventoryError as exc:
            raise EnrollError(f"The inventory would be invalid: {exc}") from exc

        result = {
            "operation": "enroll_guest",
            "dry_run": req.dry_run,
            "target": req.name,
            "kind": kind,
            "vmid": req.vmid,
            "groups": sorted({"enrolled", *req.groups}),
            "entry": entry,
            "fingerprint": fingerprint,
            "known_hosts": f"{req.address} {key_line}" if key_line else None,
        }
        if fingerprint_check:
            result["fingerprint_check"] = fingerprint_check
        if discovered:
            result["address_discovered"] = req.address
        # What the confirmation dialog shows (built by the runner, not by the model).
        result["plan"] = {k: result[k] for k in ("target", "kind", "vmid", "groups", "fingerprint")} | {
            **({"fingerprint_check": fingerprint_check} if fingerprint_check else {}),
            "address": req.address, "users": [entry.get("ib_read_user"), entry.get("ib_write_user")]
        }  # fmt: skip
        if req.dry_run:
            return result
        (self._dir / ENROLLED_FILE).write_text(json.dumps(new, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        changed = [ENROLLED_FILE]
        if key_line:
            self._write_known_host(req.address, key_line)  # type: ignore[arg-type]
            changed.append(KNOWN_HOSTS_FILE)
        where = f" at {req.address}" if req.address else f" through {via}"
        result["committed"] = bool(self._commit(changed, f"enroll({req.name}): {guest['type']} {req.vmid}{where}"))
        return result

    @staticmethod
    def _with_entry(enrolled: dict[str, Any], name: str, entry: dict[str, Any], groups: tuple[str, ...]) -> dict[str, Any]:
        children = {g: {"hosts": {h: v for h, v in (d.get("hosts") or {}).items() if h != name}}
                    for g, d in ((enrolled.get("all") or {}).get("children") or {}).items()}  # fmt: skip
        children.setdefault("enrolled", {"hosts": {}})["hosts"][name] = entry
        for group in groups:
            children.setdefault(group, {"hosts": {}})["hosts"][name] = {}
        return {"all": {"children": {g: d for g, d in children.items() if d["hosts"]}}}

    def _write_known_host(self, address: str, key_line: str) -> None:
        path = self._dir / KNOWN_HOSTS_FILE
        lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
        lines = [line for line in lines if not line.startswith(f"{address} ")] + [f"{address} {key_line}"]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def git_commit(iac_dir: Path) -> Callable[[list[str], str], bool]:
    """Commit enrollment files in the IaC repo, with the same identity as applied plans."""
    import subprocess

    def commit(paths: list[str], message: str) -> bool:
        def git(*args: str) -> int:
            return subprocess.run(
                ["git", "-c", "user.name=infra-brain-runner", "-c", "user.email=runner@infra-brain.local", *args],
                cwd=iac_dir, capture_output=True, timeout=60, check=False,
            ).returncode  # fmt: skip

        if not (iac_dir / ".git").exists():
            git("init", "-q")
        git("add", "--", *paths)
        return git("commit", "-q", "-m", message) == 0

    return commit


def guest_addresses(api: Any) -> Callable[[dict[str, Any]], list[str]]:
    """IPv4/IPv6 addresses of a guest: the LXC interfaces API, or the QEMU guest agent."""

    def read(guest: dict[str, Any]) -> list[str]:
        node, vmid = guest["node"], int(guest["vmid"])
        if guest["type"] == "lxc":
            return [r[k] for r in api.nodes(node).lxc(vmid).interfaces.get() for k in ("inet", "inet6") if r.get(k)]
        rows = api.nodes(node).qemu(vmid).agent("network-get-interfaces").get().get("result", [])
        return [f"{a['ip-address']}/{a.get('prefix', 32)}" for r in rows for a in r.get("ip-addresses", []) if a.get("ip-address")]

    return read


_SHA256 = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


def creation_fingerprints(api: Any) -> Callable[[dict[str, Any]], list[str]]:
    """Host key fingerprints in the newest vzcreate task log of a container ([] when there is none)."""

    def read(guest: dict[str, Any]) -> list[str]:
        node, vmid = guest["node"], int(guest["vmid"])
        tasks = api.nodes(node).tasks.get(vmid=vmid, typefilter="vzcreate", limit=1)
        if not tasks:
            return []
        lines = api.nodes(node).tasks(tasks[0]["upid"]).log.get(limit=1000)
        return sorted({m.group(0) for row in lines for m in _SHA256.finditer(str(row.get("t", "")))})

    return read


def guest_file_reader(api: Any) -> Callable[[str, int, str], str]:
    """Read a file inside a QEMU guest through its agent (VM.GuestAgent.FileRead on PVE 9, VM.Monitor on 8)."""

    def read(node: str, vmid: int, path: str) -> str:
        return str(api.nodes(node).qemu(vmid).agent("file-read").get(file=path).get("content", ""))

    return read
