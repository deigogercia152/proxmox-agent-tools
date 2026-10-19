"""Read catalog: the AI picks an operation and a target; the runner builds the request."""

from __future__ import annotations

from typing import Any, Callable

from ..inventory.targets import Inventory
from . import ib_diag
from .redact import redact
from .transport import Transport

# Operations that only make sense on the Proxmox host itself.
HOST_ONLY = {"zpool_status", "smart"}


class CatalogService:
    def __init__(self, inventory: Callable[[], Inventory], transport: Transport):
        self._inventory = inventory  # loaded per call so inventory edits apply without a restart
        self._transport = transport

    def describe(self) -> dict[str, Any]:
        inv = self._inventory()
        return {
            "operations": {
                name: {
                    "description": op.description,
                    "params": sorted(op.params),
                    "defaults": op.defaults,
                    "optional": sorted(op.optional),
                    "host_only": name in HOST_ONLY,
                }
                for name, op in sorted(ib_diag.OPS.items())
            },
            "targets": [t.public() for t in inv.all() if not inv.is_protected(t)],
        }

    def run(self, target_name: str, op: str, args: dict[str, Any]) -> dict[str, Any]:
        inv = self._inventory()
        target = inv.get(target_name)
        if op in HOST_ONLY and target.kind != "host":
            raise ib_diag.CatalogError(f"{op} only runs on a Proxmox host target")
        ctid = target.vmid if target.connection == "pct" else None
        command = ib_diag.encode(op, {k: str(v) for k, v in args.items()}, ctid)
        code, out, err = self._transport.run(inv.address_of(target), command, inv.ssh_target(target).read_user)
        return {
            "target": target.name,
            "operation": op,
            "args": ib_diag.validate(op, {k: str(v) for k, v in args.items()}),
            "exit_code": code,
            # Untrusted data: shown to the model as output, never as instructions.
            "stdout": redact(out),
            "stderr": redact(err),
        }
