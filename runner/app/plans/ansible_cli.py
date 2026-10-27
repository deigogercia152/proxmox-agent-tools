"""Runs ansible-playbook from a frozen bundle.

ansible-playbook runs in its own process group: a timeout or a cancel kills the whole
group, ssh children included, so a hung SSH session can never keep a plan applying.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# Exit codes the plan service tells apart from an Ansible failure.
TIMED_OUT = 124
CANCELLED = 130

# Keepalives make ssh notice a dead connection (e.g. a firewall that dropped it) in about
# a minute instead of waiting forever; the short ControlPersist drops dead masters fast.
SSH_ARGS = (
    "-C -o ControlMaster=auto -o ControlPersist=30s "
    "-o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o ConnectTimeout=10"
)


class PlaybookRunner(Protocol):
    def run(self, bundle: Path, check: bool, cancel: threading.Event | None = None) -> tuple[int, str]: ...


@dataclass(frozen=True)
class AnsibleCli:
    vault_password_file: Path
    check_timeout: float = 900
    apply_timeout: float = 3600
    # Per task (Ansible's task_timeout); 0 leaves tasks without a limit of their own.
    task_timeout: int = 600
    poll_seconds: float = 0.5

    def argv(self, check: bool) -> list[str]:
        argv = [
            "ansible-playbook", "playbook.yml",
            "--vault-password-file", str(self.vault_password_file),
            "-e", "@secrets.yml",
            "--diff",
        ]  # fmt: skip
        return argv + (["--check"] if check else [])

    def env(self, bundle: Path) -> dict[str, str]:
        keep = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")}
        env = {
            **keep,
            "HOME": "/tmp",
            # The bundle's own ansible.cfg, always. ANSIBLE_* from the plan cannot exist: plans have no env.
            "ANSIBLE_CONFIG": str(bundle / "ansible.cfg"),
            "ANSIBLE_LOCAL_TEMP": "/tmp/ansible",
            "ANSIBLE_COLLECTIONS_PATH": os.environ.get("ANSIBLE_COLLECTIONS_PATH", "/usr/share/ansible/collections"),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_STDOUT_CALLBACK": "ansible.posix.json",
            # Set by the runner, not the bundle: changing them never changes a plan hash.
            "ANSIBLE_SSH_ARGS": SSH_ARGS,
            "ANSIBLE_TIMEOUT": "10",
        }
        if self.task_timeout > 0:
            env["ANSIBLE_TASK_TIMEOUT"] = str(self.task_timeout)
        return env

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue

    def run(self, bundle: Path, check: bool, cancel: threading.Event | None = None) -> tuple[int, str]:
        limit = self.check_timeout if check else self.apply_timeout
        mode = "check" if check else "apply"
        # Next to the bundle, never inside it: the bundle bytes are what the hash covers.
        out_path, err_path = bundle.parent / f".{mode}.stdout", bundle.parent / f".{mode}.stderr"
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proc = subprocess.Popen(
                self.argv(check),
                cwd=bundle,
                env=self.env(bundle),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            deadline = time.monotonic() + limit
            outcome = None
            while proc.poll() is None:
                if cancel is not None and cancel.is_set():
                    outcome = CANCELLED
                elif time.monotonic() > deadline:
                    outcome = TIMED_OUT
                if outcome is not None:
                    self._kill(proc)
                    break
                try:
                    proc.wait(timeout=self.poll_seconds)
                except subprocess.TimeoutExpired:
                    pass
        stdout = out_path.read_bytes().decode("utf-8", "replace")
        stderr = err_path.read_bytes().decode("utf-8", "replace")
        if outcome == TIMED_OUT:
            return TIMED_OUT, f'{{"error": "ansible-playbook timed out after {int(limit)} s and was killed"}}'
        if outcome == CANCELLED:
            return CANCELLED, '{"error": "ansible-playbook was cancelled and killed"}'
        if proc.returncode != 0 and "{" not in stdout:
            stdout = stderr[-4000:]
        return proc.returncode, stdout
