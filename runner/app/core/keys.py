"""Public halves of the runner's SSH keys, derived from the private keys it already holds.

Docker secrets only ship the private keys, so the public key is read with
`ssh-keygen -y -f <key>`. Results are cached per file (path, mtime, size): a rotated
key is derived again, an unchanged one is not.
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Callable

_KEY_TYPES = ("ssh-", "ecdsa-", "sk-")


class KeyUnavailable(RuntimeError):
    pass


def _ssh_keygen(path: Path) -> str:
    done = subprocess.run(
        ["ssh-keygen", "-y", "-f", str(path)], capture_output=True, text=True, timeout=10, check=False
    )
    if done.returncode != 0:
        raise KeyUnavailable(f"ssh-keygen could not read {path.name}: {done.stderr.strip() or done.returncode}")
    return done.stdout


class PublicKeys:
    def __init__(self, run: Callable[[Path], str] = _ssh_keygen):
        self._run = run
        self._cache: dict[tuple[str, int, int], str] = {}
        self._lock = threading.Lock()

    def get(self, path: Path) -> str:
        """'<type> <base64>' of the key pair whose private key is `path`, without the comment."""
        path = Path(path)
        info = path.stat()  # FileNotFoundError when the key is not there
        cache_key = (str(path), info.st_mtime_ns, info.st_size)
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]
        lines = self._run(path).strip().splitlines()
        fields = lines[0].split() if len(lines) == 1 else []
        if len(fields) < 2 or not fields[0].startswith(_KEY_TYPES):
            raise KeyUnavailable(f"{path.name} did not yield an SSH public key")
        value = f"{fields[0]} {fields[1]}"
        with self._lock:
            self._cache[cache_key] = value
        return value


_DEFAULT = PublicKeys()


def public_key(path: Path) -> str:
    """Public key for the private key at `path`; FileNotFoundError or KeyUnavailable otherwise."""
    return _DEFAULT.get(path)
