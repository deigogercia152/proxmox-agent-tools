"""Runs ansible-playbook from a frozen bundle."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class PlaybookRunner(Protocol):
    def run(self, bundle: Path, check: bool) -> tuple[int, str]: ...


@dataclass(frozen=True)
class AnsibleCli:
    vault_password_file: Path
    check_timeout: int = 900
    apply_timeout: int = 3600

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
        return {
            **keep,
            "HOME": "/tmp",
            # The bundle's own ansible.cfg, always. ANSIBLE_* from the plan cannot exist: plans have no env.
            "ANSIBLE_CONFIG": str(bundle / "ansible.cfg"),
            "ANSIBLE_LOCAL_TEMP": "/tmp/ansible",
            "ANSIBLE_COLLECTIONS_PATH": os.environ.get("ANSIBLE_COLLECTIONS_PATH", "/usr/share/ansible/collections"),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_STDOUT_CALLBACK": "ansible.posix.json",
        }

    def run(self, bundle: Path, check: bool) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                self.argv(check),
                cwd=bundle,
                env=self.env(bundle),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.check_timeout if check else self.apply_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return 124, '{"error": "ansible-playbook timed out"}'
        out = proc.stdout.decode("utf-8", "replace")
        if proc.returncode != 0 and "{" not in out:
            out = proc.stderr.decode("utf-8", "replace")[-4000:]
        return proc.returncode, out
