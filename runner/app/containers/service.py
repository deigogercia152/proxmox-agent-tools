"""Restart one Docker container of an allowlisted compose project: a guarded action, not a plan.

A plan would snapshot the whole VM for a `docker restart`. Here the runner checks the container's
compose project against the allowlist, the user approves each call (preview + token in mcp-actions),
and every restart is appended to a log no endpoint truncates. Runs over SSH with the write key,
like Yolo, but only the two fixed commands below.
"""

from __future__ import annotations

import json
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..catalog.ib_diag import CONTAINER, CatalogError
from ..catalog.redact import redact
from ..inventory.targets import Inventory
from ..yolo.service import Executor

_PROJECT_LABEL = '{{index .Config.Labels "com.docker.compose.project"}}'


class ContainerRefused(PermissionError):
    pass


class ContainerNotFound(LookupError):
    pass


class ContainerBusy(RuntimeError):
    pass


class ContainerFailed(RuntimeError):
    pass


class ContainerService:
    def __init__(
        self,
        *,
        inventory: Callable[[], Inventory],
        executor: Executor,
        projects: tuple[str, ...],
        log_file: Path,
        busy: Callable[[str], bool] = lambda _name: False,
    ):
        self._inventory = inventory
        self._executor = executor
        self._projects = projects
        self._log = log_file
        self._busy = busy
        self._lock = threading.Lock()

    def restart(self, target_name: str, container: str, dry_run: bool) -> dict[str, Any]:
        try:
            container = CONTAINER(container)
        except CatalogError as exc:
            raise ValueError(str(exc)) from exc
        inv = self._inventory()
        target = inv.get(target_name)  # UnknownTarget / ForbiddenTarget for unknown or protected targets
        if self._busy(target.name):
            raise ContainerBusy(f"A plan is applying on {target.name}; restart the container after it finishes.")
        quoted = shlex.quote(container)
        code, out, err = self._executor.run(target, inv, f"docker inspect --type container --format {shlex.quote(_PROJECT_LABEL)} {quoted}", None)
        if code != 0:
            raise ContainerNotFound(f"No container {container!r} on {target.name}: {redact(err.strip())[:300]}")
        project = out.strip()
        if project not in self._projects:
            raise ContainerRefused(
                f"{container} belongs to compose project {project or '(none)'!r}; only containers of "
                f"{', '.join(self._projects)} can be restarted this way. Use a plan for anything else."
            )
        plan = {"target": target.name, "container": container, "compose_project": project, "action": "restart", "snapshot": None}
        if dry_run:
            return {"operation": "restart_container", "dry_run": True, "plan": plan}
        code, out, err = self._executor.run(target, inv, f"docker restart {quoted}", None)
        out, err = redact(out[-2000:]), redact(err[-2000:])
        self._record({"target": target.name, "container": container, "compose_project": project, "exit_code": code, "stderr_tail": err[-500:]})
        if code != 0:
            raise ContainerFailed(f"docker restart {container} failed on {target.name} (exit {code}): {err.strip()[:500]}")
        return {"operation": "restart_container", "dry_run": False, "plan": plan, "exit_code": code, "stdout": out, "stderr": err}

    def _record(self, entry: dict[str, Any]) -> None:
        line = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "action": "restart_container", **entry}
        with self._lock:
            self._log.parent.mkdir(parents=True, exist_ok=True)
            with self._log.open("a", encoding="utf-8") as fh:  # append only; no endpoint truncates it
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
