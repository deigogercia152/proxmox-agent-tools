"""SSH transport for the read catalog: always the `diag` user, whose key is bound
to the ib-diag forced command on every target."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

MAX_BYTES = 1024 * 1024


class TransportError(RuntimeError):
    pass


class Transport(Protocol):
    def run(self, address: str, command: str) -> tuple[int, str, str]: ...


@dataclass(frozen=True)
class SshTransport:
    key_file: Path
    known_hosts: Path
    user: str = "diag"
    timeout: int = 60

    def argv(self, address: str, command: str) -> list[str]:
        return [
            "ssh",
            "-F", "/dev/null",
            "-i", str(self.key_file),
            "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.known_hosts}",
            "-o", "ConnectTimeout=10",
            "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes",
            "-l", self.user,
            "--", address, command,
        ]  # fmt: skip

    def run(self, address: str, command: str) -> tuple[int, str, str]:
        try:
            proc = subprocess.run(
                self.argv(address, command),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportError(f"SSH to {address} timed out after {self.timeout}s") from exc
        if proc.returncode == 255:
            raise TransportError(f"SSH to {address} failed: {proc.stderr[:500].decode('utf-8', 'replace').strip()}")
        return (
            proc.returncode,
            proc.stdout[:MAX_BYTES].decode("utf-8", "replace"),
            proc.stderr[:8192].decode("utf-8", "replace"),
        )
