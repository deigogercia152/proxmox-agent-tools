"""Content-addressed plan bundles.

A bundle is the frozen, self-contained directory Ansible runs from: the playbook,
its files, a copy of the IaC roles, an inventory generated with ONLY the allowed
targets and the runner's connection settings, a fixed ansible.cfg and the
encrypted secrets it references. Its hash covers every byte, so an approval binds
to exactly what was rehearsed; apply recomputes it and refuses any difference.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any

from ..inventory.targets import Inventory, Target

ANSIBLE_CFG = """\
# Written by the runner. Plans cannot ship their own ansible.cfg or plugin directories.
[defaults]
inventory = inventory.yml
roles_path = roles
stdout_callback = ansible.posix.json
host_key_checking = True
retry_files_enabled = False
any_errors_fatal = True
interpreter_python = auto_silent
forks = 5
nocows = 1

[privilege_escalation]
become = True

[ssh_connection]
pipelining = True
"""


def _connection_vars(target: Target, inv: Inventory, ssh_dir: Path, write_user: str) -> dict[str, Any]:
    key = str(ssh_dir / "ansible_ssh_key")
    known = str(ssh_dir / "known_hosts")
    user = inv.ssh_target(target).write_user or write_user
    if target.kind == "lxc":
        return {
            "ansible_connection": "community.proxmox.proxmox_pct_remote",
            "ansible_host": inv.address_of(target),
            "ansible_user": user,
            "ansible_ssh_private_key_file": key,
            "proxmox_vmid": target.vmid,
        }
    return {
        "ansible_host": target.address,
        "ansible_user": user,
        "ansible_ssh_private_key_file": key,
        "ansible_ssh_common_args": f"-F /dev/null -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes "
        f"-o UserKnownHostsFile={known}",
    }


def render_inventory(targets: list[Target], inv: Inventory, ssh_dir: Path, write_user: str = "ansible") -> str:
    """Inventory with only allowed targets. JSON is valid YAML, so no YAML library is needed."""
    hosts = {t.name: _connection_vars(t, inv, ssh_dir, write_user) for t in targets}
    children: dict[str, dict] = {}
    for t in targets:
        for group in t.groups:
            children.setdefault(group, {"hosts": {}})["hosts"][t.name] = {}
    return json.dumps({"all": {"hosts": hosts, "children": children}}, indent=1, sort_keys=True)


def digest(root: Path) -> str:
    """sha256 over every relative path, mode bit for executables and file content, in sorted order."""
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
        if path.is_symlink():
            raise ValueError(f"Symlink in bundle: {path.relative_to(root)}")
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode() + b"\0")
        h.update(b"x" if path.stat().st_mode & stat.S_IXUSR else b"-")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def _freeze(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            path.chmod(0o444)
    for path in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        path.chmod(0o555)
    root.chmod(0o555)


def build(
    staging: Path,
    *,
    playbook: str,
    files: dict[str, str],
    roles_dir: Path | None,
    inventory_text: str,
    secrets_text: str,
    meta: dict[str, Any],
) -> str:
    """Write a bundle into `staging` (must not exist), freeze it and return its hash."""
    staging.mkdir(parents=True)
    (staging / "playbook.yml").write_text(playbook, encoding="utf-8")
    (staging / "ansible.cfg").write_text(ANSIBLE_CFG, encoding="utf-8")
    (staging / "inventory.yml").write_text(inventory_text, encoding="utf-8")
    (staging / "secrets.yml").write_text(secrets_text or "{}\n", encoding="utf-8")
    (staging / "plan.json").write_text(json.dumps(meta, indent=1, sort_keys=True), encoding="utf-8")
    for rel, content in sorted(files.items()):
        target = staging / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if roles_dir is not None and roles_dir.is_dir():
        shutil.copytree(roles_dir, staging / "roles", symlinks=False, ignore=shutil.ignore_patterns(".*"))
    else:
        (staging / "roles").mkdir()
    value = digest(staging)
    _freeze(staging)
    return value


def remove(root: Path) -> None:
    """Delete a frozen bundle (used when a staging bundle duplicates an existing one)."""
    for path in [root, *root.rglob("*")]:
        if path.is_dir():
            os.chmod(path, 0o755)
    shutil.rmtree(root)
