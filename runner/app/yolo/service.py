"""Yolo mode: shell access to chosen targets, only while the user switched it on outside the chat.

The user runs `ib-yolo on --ttl 30m --scope guest-nw,1001 --reason "..."` on the management VM.
That writes the state file, which the runner reads but cannot write (read-only mount), and
which no plan or Yolo command can reach (the management VM is never a target). So nothing
the model says, pastes or plans can switch it on.

While it is on, and only for the targets in its scope, yolo_exec and yolo_write_file run as
root over SSH with the runner's write key. Every action is appended to the Yolo log (no
endpoint removes it) and to a change note in the vault. Each guest gets a snapshot the first
time it is touched in an activation. A few limits hold even then (see _LIMITS); they are a
best-effort fence on the command text, not a sandbox.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from ..catalog.redact import redact
from ..docs.writer import NoteError, NoteWriter
from ..inventory.targets import ForbiddenTarget, Inventory, InventoryError, Target, UnknownTarget

MAX_TTL_SECONDS = 2 * 3600
MAX_OUTPUT = 20_000
MAX_COMMAND = 4000
MAX_FILE = 200_000
_ID = re.compile(r"^[a-z0-9]{6,32}$")


class YoloRefused(PermissionError):
    pass


# (pattern on the command text, reason). Checked on every yolo_exec; a match refuses it.
_LIMITS = [
    (re.compile(r"\b(reboot|poweroff|halt|shutdown)\b|systemctl\s+(reboot|poweroff|halt|kexec)|\binit\s+[06]\b"),
     "rebooting or powering off the Proxmox host cuts the AI's own session: the user does that", "host"),
    (re.compile(r"\b(qm|pct)\s+delsnapshot\b|\bzfs\s+destroy\b[^\n]*@|\blvremove\b|\bpvesm\s+free\b|\bvzdump\b[^\n]*--remove"),
     "deleting snapshots or backups is never allowed", None),
    (re.compile(r"/var/lib/vz/dump|\.vma(\.zst|\.lzo|\.gz)?\b|\.tar\.zst\b[^\n]*\brm\b|\brm\b[^\n]*(dump|backup)"),
     "touching backups is never allowed", None),
    (re.compile(r"ib-yolo|infra-brain/yolo"), "the Yolo state and log are off limits", None),
]  # fmt: skip


class Executor(Protocol):
    def run(self, target: Target, inv: Inventory, script: str, stdin: bytes | None) -> tuple[int, str, str]: ...


@dataclass(frozen=True)
class SshExecutor:
    """root shell on a target: its own SSH with the write key (sudo unless root), or `pct exec` on its host."""

    key_file: Path
    known_hosts: tuple[Path, ...]
    write_user: str = "ansible"
    timeout: int = 300

    def _ssh(self, address: str, user: str, command: str) -> list[str]:
        return [
            "ssh", "-F", "/dev/null", "-i", str(self.key_file),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={' '.join(str(p) for p in self.known_hosts)}",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
            "-l", user, "--", address, command,
        ]  # fmt: skip

    def run(self, target: Target, inv: Inventory, script: str, stdin: bytes | None) -> tuple[int, str, str]:
        ssh = inv.ssh_target(target)
        user = ssh.write_user or self.write_user
        inner = f"pct exec {int(target.vmid)} -- bash -c {shlex.quote(script)}" if target.connection == "pct" else (
            f"bash -c {shlex.quote(script)}"
        )  # fmt: skip
        command = inner if user == "root" else f"sudo -n {inner}"
        try:
            proc = subprocess.run(
                self._ssh(inv.address_of(target), user, command),
                input=stdin if stdin is not None else b"",
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"Timed out after {self.timeout}s"
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")


class YoloService:
    def __init__(
        self,
        *,
        state_file: Path,
        log_file: Path,
        inventory: Callable[[], Inventory],
        executor: Executor,
        notes: NoteWriter | None,
        snapshot: Callable[[Target, str], dict[str, Any]] | None = None,
        docs_folder: str = "documentacion",
        clock: Callable[[], float] = time.time,
    ):
        self._state_file = state_file
        self._log = log_file
        self._inventory = inventory
        self._executor = executor
        self._notes = notes
        self._snapshot = snapshot
        self._docs = docs_folder
        self._clock = clock
        self._lock = threading.Lock()

    # --- state ----------------------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        """The activation, as the user's ib-yolo wrote it; inactive when missing, expired, off or malformed."""
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"active": False}
        try:
            started, expires = float(raw["started_at"]), float(raw["expires_at"])
            scope = [str(s) for s in raw["scope"]]
            ident, reason = str(raw["id"]), str(raw["reason"])
        except (KeyError, TypeError, ValueError):
            return {"active": False, "error": "Unreadable Yolo state"}
        now = self._clock()
        too_long = expires - started > MAX_TTL_SECONDS + 60 or started > now + 60  # a future start would stretch the cap
        if not raw.get("active") or not _ID.match(ident) or not scope or too_long:
            return {"active": False}
        if now >= expires:
            return {"active": False, "expired_at": expires}
        return {"active": True, "id": ident, "scope": scope, "reason": reason, "expires_at": expires,
                "remaining_seconds": int(expires - now)}  # fmt: skip

    def _target(self, name: str, state: dict[str, Any]) -> tuple[Target, Inventory]:
        if not state.get("active"):
            raise YoloRefused("Yolo mode is off. Only the user can switch it on, on the management VM (ib-yolo on).")
        inv = self._inventory()
        try:
            target = inv.get(name)
        except ForbiddenTarget as exc:
            raise YoloRefused(f"{name} is protected: not even Yolo reaches it.") from exc
        except (InventoryError, UnknownTarget) as exc:
            raise YoloRefused(str(exc)) from exc
        if inv.is_protected(target):
            raise YoloRefused(f"{name} is protected: not even Yolo reaches it.")
        scope = set(state["scope"])
        if target.name not in scope and (target.vmid is None or str(target.vmid) not in scope):
            raise YoloRefused(f"{name} is not in the Yolo scope ({', '.join(state['scope'])}).")
        return target, inv

    # --- actions --------------------------------------------------------------------------------

    def exec(self, target_name: str, command: str) -> dict[str, Any]:
        if not command.strip() or len(command) > MAX_COMMAND:
            raise YoloRefused(f"The command must have 1 to {MAX_COMMAND} characters.")
        state = self.state()
        target, inv = self._target(target_name, state)
        for pattern, reason, only in _LIMITS:
            if (only is None or target.kind == only) and pattern.search(command):
                self._record(state, target, {"action": "exec", "command": command, "refused": reason})
                raise YoloRefused(f"Refused even in Yolo mode: {reason}.")
        return self._run(state, target, inv, "exec", command, None, {"command": command})

    def write_file(self, target_name: str, path: str, content: str) -> dict[str, Any]:
        if not re.fullmatch(r"/[A-Za-z0-9._@+/-]{1,255}", path) or ".." in path.split("/"):
            raise YoloRefused(f"Invalid path: {path!r}")
        if len(content) > MAX_FILE:
            raise YoloRefused(f"File too large (max {MAX_FILE} characters).")
        state = self.state()
        target, inv = self._target(target_name, state)
        if re.search(r"ib-yolo|infra-brain/yolo|/var/lib/vz/dump", path):
            raise YoloRefused("Refused even in Yolo mode: Yolo state, log and backups are off limits.")
        script = f"install -D -m 0644 /dev/stdin {shlex.quote(path)}"
        sha = hashlib.sha256(content.encode()).hexdigest()
        return self._run(state, target, inv, "write_file", script, content.encode(), {"path": path, "sha256": sha})

    def _run(self, state, target, inv, action, script, stdin, what) -> dict[str, Any]:
        snapshot = self._first_touch(state, target)
        code, out, err = self._executor.run(target, inv, script, stdin)
        out, err = redact(out[-MAX_OUTPUT:]), redact(err[-8000:])
        entry = {"action": action, **what, "exit_code": code, "stdout_tail": out[-2000:], "snapshot": snapshot}
        self._record(state, target, entry)
        return {"target": target.name, "exit_code": code, "stdout": out, "stderr": err, "snapshot": snapshot,
                "yolo_remaining_seconds": state["remaining_seconds"]}  # fmt: skip

    def _first_touch(self, state: dict[str, Any], target: Target) -> dict[str, Any] | None:
        """Snapshot a guest the first time this activation touches it (never deletes any)."""
        marker = self._log.parent / f".{state['id']}.{target.name}.snapshot"
        with self._lock:
            if marker.exists():
                return None
            if target.kind == "host" or self._snapshot is None:
                result: dict[str, Any] = {"snapshot": None, "reason": "no snapshot for the host" if target.kind == "host" else "snapshots not configured"}
            else:
                try:
                    result = self._snapshot(target, f"yolo-{state['id']}")
                except Exception as exc:  # e.g. storage without snapshots: say so, do not block the user's Yolo
                    result = {"snapshot": None, "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps(result), encoding="utf-8")
        return result

    # --- record ---------------------------------------------------------------------------------

    def _record(self, state: dict[str, Any], target: Target, entry: dict[str, Any]) -> None:
        line = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "activation": state["id"], "reason": state["reason"],
                "target": target.name, **entry}  # fmt: skip
        with self._lock:
            self._log.parent.mkdir(parents=True, exist_ok=True)
            with self._log.open("a", encoding="utf-8") as fh:  # append only; no endpoint truncates it
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._note(state, line)

    def _note(self, state: dict[str, Any], line: dict[str, Any]) -> None:
        if self._notes is None:
            return
        day = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        slug = re.sub(r"[^a-z0-9]+", "-", state["reason"].lower()).strip("-")[:40] or state["id"]
        note = f"{self._docs}/cambios/{day}-yolo-{slug}.md"
        what = line.get("command") or f"write {line.get('path')} (sha256 {str(line.get('sha256'))[:12]})"
        outcome = f"refused: {line['refused']}" if "refused" in line else f"exit {line.get('exit_code')}"
        row = f"- {line['time']} · `{line['target']}` · `{what[:300]}` · {outcome}"
        try:
            current = self._notes.current(note)
            if current is None:
                header = (
                    f"---\ntipo: cambio\nfecha: {day}\nestado: yolo\n---\n# Yolo: {state['reason']}\n\n"
                    f"Activación `{state['id']}`, alcance: {', '.join(state['scope'])}. Registro automático del "
                    "runner: cada comando y fichero escrito, con su resultado. Revisar y completar.\n\n## Acciones\n"
                )
                self._notes.create(note, header + row + "\n", author=f"yolo {state['id']}")
            else:
                text = current.decode("utf-8", "replace").rstrip("\n") + "\n" + row + "\n"
                self._notes.update(note, text, hashlib.sha256(current).hexdigest(), author=f"yolo {state['id']}")
        except NoteError:
            pass  # the log is the record; the note is a summary
