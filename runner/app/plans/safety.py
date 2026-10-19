"""Safety around apply: snapshots and host config backups before, health checks after.

- Guests (VM/LXC): a Proxmox snapshot `ib-<plan id>` (disk only, no RAM state, which
  also works with PCI passthrough). Proxmox's own feature check says up front whether
  the storage supports it; the dialog lists guests that cannot be snapshotted.
- The Proxmox host: no snapshot exists, so the config files plans usually touch are
  copied first through the read channel into the plan directory.
- Health checks: http_check from the read catalog, compared with the expected status.

If a planned snapshot fails, apply does not start.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable

from ..catalog import ib_diag
from ..catalog.transport import Transport
from ..inventory.targets import Inventory, Target

HOST_BACKUP_FILES = (
    "/etc/network/interfaces",
    "/etc/default/grub",
    "/etc/kernel/cmdline",
    "/etc/modules",
    "/etc/fstab",
    "/etc/hosts",
)
_STATUS_LINE = re.compile(r"^HTTP/\S+\s+(\d{3})", re.MULTILINE)


class SnapshotFailed(RuntimeError):
    pass


def snapshot_name(plan_id: str) -> str:
    return f"ib-{plan_id}"  # Proxmox snapshot names: letter first, [A-Za-z0-9_-], max 40


class ProxmoxSnapshots:
    """Snapshots through the Proxmox API with the exec token (VM.Snapshot on /vms, NoAccess on 105)."""

    def __init__(self, api: Any, protected_vmids: tuple[int, ...], timeout: int = 300):
        self._api = api
        self._protected = set(protected_vmids)
        self._timeout = timeout

    def _locate(self, vmid: int) -> tuple[str, str]:
        for r in self._api.cluster.resources.get(type="vm"):
            if int(r.get("vmid", -1)) == vmid:
                return r["node"], r["type"]
        raise SnapshotFailed(f"Guest {vmid} not found in the cluster")

    def _endpoint(self, vmid: int):
        if vmid in self._protected:
            raise SnapshotFailed(f"Guest {vmid} is protected")
        node, kind = self._locate(vmid)
        return node, getattr(self._api.nodes(node), kind)(vmid)

    def supported(self, vmid: int) -> bool:
        _, endpoint = self._endpoint(vmid)
        return bool(endpoint.feature.get(feature="snapshot").get("hasFeature"))

    def _wait(self, node: str, upid: str) -> None:
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            status = self._api.nodes(node).tasks(upid).status.get()
            if status.get("status") == "stopped":
                if status.get("exitstatus") != "OK":
                    raise SnapshotFailed(f"Task {upid} ended with {status.get('exitstatus')}")
                return
            time.sleep(2)
        raise SnapshotFailed(f"Task {upid} did not finish in {self._timeout}s")

    def create(self, vmid: int, name: str, description: str) -> None:
        node, endpoint = self._endpoint(vmid)
        params = {"snapname": name, "description": description[:200]}
        if self._locate(vmid)[1] == "qemu":
            params["vmstate"] = 0
        self._wait(node, endpoint.snapshot.post(**params))

    def rollback(self, vmid: int, name: str) -> None:
        node, endpoint = self._endpoint(vmid)
        self._wait(node, endpoint.snapshot(name).rollback.post())

    def prune(self, vmid: int, keep: int) -> list[str]:
        """Delete the runner's own snapshots (ib-*) beyond the newest `keep`. Others are never touched."""
        node, endpoint = self._endpoint(vmid)
        ours = [s for s in endpoint.snapshot.get() if str(s.get("name", "")).startswith("ib-")]
        ours.sort(key=lambda s: int(s.get("snaptime", 0)), reverse=True)
        deleted = []
        for snap in ours[keep:]:
            self._wait(node, endpoint.snapshot(snap["name"]).delete())
            deleted.append(snap["name"])
        return deleted


class SafetyHooks:
    def __init__(
        self,
        *,
        inventory: Callable[[], Inventory],
        snapshots: ProxmoxSnapshots | None,
        transport: Transport | None,
        catalog_run: Callable[[str, str, dict], dict] | None,
        data_dir: Path,
        snapshot_keep: int = 0,
    ):
        self._inventory = inventory
        self._snapshots = snapshots
        self._transport = transport
        self._catalog_run = catalog_run
        self._dir = data_dir / "plans"
        # Runner snapshots kept per guest after a new one; 0 keeps them all.
        self._keep = snapshot_keep

    # --- before apply -----------------------------------------------------------------

    def plan_snapshots(self, targets: list[Target]) -> tuple[list[str], list[str]]:
        planned, impossible = [], []
        for t in targets:
            if t.kind == "host":
                impossible.append(f"{t.name} (host: config files backed up instead)")
            elif self._snapshots is None:
                impossible.append(f"{t.name} (Proxmox API not configured)")
            else:
                try:
                    ok = self._snapshots.supported(t.vmid)  # type: ignore[arg-type]
                except Exception as exc:  # the dialog must still open; it says why
                    ok, reason = False, type(exc).__name__
                else:
                    reason = "storage does not support snapshots"
                (planned if ok else impossible).append(t.name if ok else f"{t.name} ({reason})")
        return planned, impossible

    def snapshot(self, plan_id: str, targets: list[Target]) -> list[dict[str, Any]]:
        planned, _ = self.plan_snapshots(targets)
        taken = []
        for t in targets:
            if t.kind == "host":
                taken.append(self._backup_host(plan_id, t))
            elif t.name in planned:
                try:
                    self._snapshots.create(t.vmid, snapshot_name(plan_id), f"infra-brain plan {plan_id}")  # type: ignore[union-attr,arg-type]
                except Exception as exc:
                    raise SnapshotFailed(f"Snapshot of {t.name} failed, nothing was applied: {exc}") from exc
                entry = {"target": t.name, "vmid": t.vmid, "snapshot": snapshot_name(plan_id)}
                if self._keep > 0:
                    try:
                        entry["pruned"] = self._snapshots.prune(t.vmid, self._keep)  # type: ignore[union-attr,arg-type]
                    except Exception as exc:  # retention is housekeeping: it never blocks the apply
                        entry["prune_error"] = f"{type(exc).__name__}: {exc}"[:300]
                taken.append(entry)
        return taken

    def _backup_host(self, plan_id: str, target: Target) -> dict[str, Any]:
        if self._transport is None:
            raise SnapshotFailed("No read channel to back up the host configuration; nothing was applied.")
        inv = self._inventory()
        dest = self._dir / plan_id / "host-backup" / target.name
        dest.mkdir(parents=True, exist_ok=True)
        saved = []
        for path in HOST_BACKUP_FILES:
            code, out, _ = self._transport.run(
                inv.address_of(target), ib_diag.encode("read_file", {"path": path}), inv.ssh_target(target).read_user
            )
            if code == 0:
                (dest / path.strip("/").replace("/", "__")).write_text(out, encoding="utf-8")
                saved.append(path)
        return {"target": target.name, "backup": saved, "backup_dir": str(dest)}

    def rollback(self, taken: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Roll guests back to their plan snapshot. Host backups are restored by a new plan."""
        results = []
        for entry in taken:
            if "snapshot" not in entry:
                results.append({**entry, "ok": False, "error": "Host: restore the backed-up files with a new plan."})
                continue
            try:
                self._snapshots.rollback(entry["vmid"], entry["snapshot"])  # type: ignore[union-attr]
                results.append({**entry, "ok": True})
            except Exception as exc:
                results.append({**entry, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return results

    # --- after apply ---------------------------------------------------------------------

    def health(self, checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results = []
        for check in checks:
            entry = {**check, "ok": False}
            if self._catalog_run is None:
                entry["error"] = "Read catalog not configured"
            else:
                try:
                    args = {"port": check["port"], "path": check.get("path", "/")}
                    if check.get("host"):
                        args["host"] = check["host"]
                    out = self._catalog_run(check["target"], "http_check", args)
                    match = _STATUS_LINE.search(out.get("stdout", ""))
                    entry["status"] = int(match.group(1)) if match else None
                    entry["ok"] = entry["status"] == int(check.get("expect_status", 200))
                    if not match:
                        entry["error"] = (out.get("stderr") or "No HTTP response")[:300]
                except Exception as exc:
                    entry["error"] = f"{type(exc).__name__}: {exc}"[:300]
            results.append(entry)
        return results
