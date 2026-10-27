"""What the runner is doing: version, running plans and their locks, the vault history and its sync.

The management VM is not a target, so this is how the AI sees the runner and vault-sync.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, HTTPException

from .docs.history import VaultHistory
from .plans.service import PlanService

_CONFLICT = re.compile(r"\(conflicted copy", re.IGNORECASE)
MAX_CONFLICTS = 50


def sync_status(vault_dir: Path, folders: tuple[str, ...], status_file: Path | None, trigger: Path | None) -> dict[str, Any]:
    """Last vault-sync run (written by scripts/vault-sync.sh) and the Nextcloud conflict copies in the vault."""
    conflicts = sorted(
        p.relative_to(vault_dir).as_posix()
        for folder in folders
        if (vault_dir / folder).is_dir()
        for p in (vault_dir / folder).rglob("*")
        if _CONFLICT.search(p.name)
    )
    result: dict[str, Any] = {"conflicts": conflicts[:MAX_CONFLICTS], "conflict_count": len(conflicts)}
    if status_file is None:
        result["last_run"] = None
        result["note"] = "VAULT_SYNC_STATUS is not set: the runner cannot see vault-sync runs."
    else:
        try:
            result["last_run"] = json.loads(status_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            result["last_run"] = None
            result["note"] = "No vault-sync run recorded yet."
        except (OSError, ValueError) as exc:
            result["last_run"] = None
            result["note"] = f"Unreadable vault-sync status ({type(exc).__name__})."
    if trigger is not None and trigger.exists():
        result["sync_requested_at"] = int(trigger.stat().st_mtime)
    result["sync_now_available"] = trigger is not None
    return result


def build_router(
    *,
    version: str,
    plans: PlanService | None,
    history: VaultHistory | None,
    vault: Callable[[], dict[str, Any]],
    trigger: Path | None,
    yolo: Any = None,
) -> APIRouter:
    router = APIRouter(tags=["status"])

    @router.get("/status")
    def status():
        active = plans.active() if plans is not None else []
        return {
            "version": version,
            "time": int(time.time()),
            "plans_configured": plans is not None,
            "active_plans": active,
            "locked_targets": sorted({t for p in active for t in (p.get("targets") or [])}),
            "vault_history": history.log(5) if history is not None else None,
            "vault_sync": vault(),
            "yolo": yolo.state() if yolo is not None else {"active": False, "configured": False},
        }

    @router.post("/vault/sync")
    def sync_now():
        """Ask the host's vault-sync.path unit for a sync now."""
        if trigger is None:
            raise HTTPException(status_code=503, detail="VAULT_SYNC_TRIGGER is not set: vault-sync runs on its timer only.")
        trigger.parent.mkdir(parents=True, exist_ok=True)
        trigger.write_text(f"requested {int(time.time())}\n", encoding="utf-8")
        return {"requested": True, "next": "Call vault_sync_status in a minute to see the result."}

    return router
