"""Git history of the vault: one commit per runner write, so any write can be inspected and undone.

The repository lives in the vault root, which vault-sync never uploads (it syncs only the
top folders). Hidden files (.obsidian, sync databases, temp files) stay out of it.
Changes that arrived from Nextcloud since the last write are committed first, on their
own, so each runner commit holds only what the runner wrote.

A failing git never fails a note write: the commit is reported as None.
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

_EMAIL = "runner@infra-brain.local"
_EXCLUDE = ".*\n*.tmp\n"


class VaultHistory:
    def __init__(self, vault_dir: Path):
        self._root = vault_dir
        self._lock = threading.Lock()

    def _git(self, *args: str, author: str | None = None) -> subprocess.CompletedProcess:
        identity = ["-c", "user.name=infra-brain-runner", "-c", f"user.email={_EMAIL}"]
        extra = ["--author", f"{author} <{_EMAIL}>"] if author and args and args[0] == "commit" else []
        return subprocess.run(
            ["git", *identity, *args, *extra], cwd=self._root, capture_output=True, timeout=60, check=False, text=True
        )

    def _ready(self) -> bool:
        if (self._root / ".git").is_dir():
            return True
        if self._git("init", "-q").returncode != 0:
            return False
        (self._root / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (self._root / ".git" / "info" / "exclude").write_text(_EXCLUDE, encoding="utf-8")
        return True

    def _commit_all(self, message: str, author: str | None = None) -> str | None:
        self._git("add", "-A")
        if self._git("diff", "--cached", "--quiet").returncode == 0:
            return None  # nothing staged
        if self._git("commit", "-q", "-m", message, author=author).returncode != 0:
            return None
        return self._git("rev-parse", "HEAD").stdout.strip() or None

    def before_write(self) -> None:
        """Commit whatever changed outside the runner (Nextcloud sync, the user) since the last write."""
        with self._lock:
            try:
                if self._ready():
                    self._commit_all("sync: changes from outside the runner")
            except (OSError, subprocess.SubprocessError):
                pass

    def record(self, paths: list[str], message: str, author: str) -> str | None:
        """Commit exactly `paths` (added, changed or removed). Returns the commit id or None."""
        with self._lock:
            try:
                if not self._ready():
                    return None
                self._git("add", "-A", "--", *paths)
                if self._git("diff", "--cached", "--quiet").returncode == 0:
                    return None
                if self._git("commit", "-q", "-m", message, author=author).returncode != 0:
                    return None
                return self._git("rev-parse", "HEAD").stdout.strip() or None
            except (OSError, subprocess.SubprocessError):
                return None

    def log(self, limit: int = 20) -> list[dict[str, str]]:
        with self._lock:
            if not (self._root / ".git").is_dir():
                return []
            out = self._git("log", f"-{int(limit)}", "--format=%H%x09%an%x09%aI%x09%s").stdout
        rows = [line.split("\t", 3) for line in out.splitlines() if line.count("\t") >= 3]
        return [{"commit": c, "author": a, "date": d, "message": m} for c, a, d, m in rows]
