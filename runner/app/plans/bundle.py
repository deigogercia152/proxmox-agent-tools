"""Content-addressed plan bundles.

A bundle is the frozen, self-contained directory Ansible runs from: the playbook,
its files, a copy of the IaC roles and of the roles shipped with this repo (managed
roles, ansible/roles), the runner's own ib-diag under managed/, an inventory generated with ONLY the allowed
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
from typing import Any, Callable

from ..catalog import ib_diag as _ib_diag
from ..inventory.targets import Inventory, Target

# Runner-owned directory in the bundle; plan files can never be written there.
MANAGED_DIR = "managed"
IB_DIAG_SOURCE = "{{ playbook_dir }}/managed/ib_diag.py"
# Host var -> private key in the runner's ssh_dir whose public half the managed roles install.
_PUBLIC_KEYS = (("ib_diag_pubkey", "diag_ssh_key"), ("ib_ansible_pubkey", "ansible_ssh_key"))


class BundleError(ValueError):
    pass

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


def _connection_vars(
    target: Target, inv: Inventory, ssh_dir: Path, write_user: str, known_hosts: tuple[Path, ...] = ()
) -> dict[str, Any]:
    key = str(ssh_dir / "ansible_ssh_key")
    files = [str(ssh_dir / "known_hosts"), *(str(p) for p in known_hosts)]
    # Several files go in one quoted value: Ansible splits ssh_common_args like a shell would.
    known = files[0] if len(files) == 1 else "'" + " ".join(files) + "'"
    user = inv.ssh_target(target).write_user or write_user
    if target.connection == "pct":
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


def runner_vars(management_addresses: tuple[str, ...], ssh_dir: Path, public_key: Callable[[Path], str]) -> dict[str, Any]:
    """Vars the managed roles need, set by the runner: management address, its public keys, ib-diag.

    A key whose private file is missing is left out, so the role reports it instead of
    installing a wrong key.
    """
    found: dict[str, Any] = {"ib_diag_source": IB_DIAG_SOURCE}
    if management_addresses:
        found["ib_management_address"] = management_addresses[0]
    for var, name in _PUBLIC_KEYS:
        if (ssh_dir / name).is_file():
            found[var] = public_key(ssh_dir / name)
    return found


def render_inventory(
    targets: list[Target],
    inv: Inventory,
    ssh_dir: Path,
    write_user: str = "ansible",
    extra_vars: dict[str, Any] | None = None,
    known_hosts: tuple[Path, ...] = (),
) -> str:
    """Inventory with only allowed targets. JSON is valid YAML, so no YAML library is needed.

    With `extra_vars` (see runner_vars), every host also gets them plus ib_kind and ib_vmid.
    """
    hosts = {}
    for t in targets:
        host = _connection_vars(t, inv, ssh_dir, write_user, known_hosts)
        if extra_vars is not None:
            host.update(extra_vars, ib_kind=t.kind)
            if t.vmid is not None:
                host["ib_vmid"] = t.vmid
        hosts[t.name] = host
    children: dict[str, dict] = {}
    for t in targets:
        for group in t.groups:
            children.setdefault(group, {"hosts": {}})["hosts"][t.name] = {}
    return json.dumps({"all": {"hosts": hosts, "children": children}}, indent=1, sort_keys=True)


def _role_names(roles_dir: Path | None) -> set[str]:
    if roles_dir is None or not roles_dir.is_dir():
        return set()
    return {p.name for p in roles_dir.iterdir() if not p.name.startswith(".")}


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
    managed_roles_dir: Path | None = None,
) -> str:
    """Write a bundle into `staging` (must not exist), freeze it and return its hash.

    With `managed_roles_dir`, its roles are copied next to the IaC roles (a name in both is
    refused, never overridden) and the runner's ib_diag.py goes to managed/.
    """
    iac = _role_names(roles_dir)
    if managed_roles_dir is not None:
        clash = sorted(iac & _role_names(managed_roles_dir))
        if clash:
            raise BundleError(
                f"Role {', '.join(clash)} exists both in the IaC repo and in the managed roles; "
                "rename the IaC role, a managed role is never overridden."
            )
        bad = sorted(rel for rel in files if rel.replace("\\", "/").split("/")[0] == MANAGED_DIR)
        if bad:
            raise BundleError(f"Plan files cannot be written under {MANAGED_DIR}/: {', '.join(bad)}")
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
    if managed_roles_dir is not None:
        if managed_roles_dir.is_dir():
            shutil.copytree(
                managed_roles_dir, staging / "roles", symlinks=False, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".*")
            )
        (staging / MANAGED_DIR).mkdir()
        shutil.copyfile(_ib_diag.__file__, staging / MANAGED_DIR / "ib_diag.py")
    value = digest(staging)
    _freeze(staging)
    return value


def remove(root: Path) -> None:
    """Delete a frozen bundle (used when a staging bundle duplicates an existing one)."""
    for path in [root, *root.rglob("*")]:
        if path.is_dir():
            os.chmod(path, 0o755)
    shutil.rmtree(root)
