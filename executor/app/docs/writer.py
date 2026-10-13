"""Atomic note writes into the Obsidian vault folder synced by nextcloudcmd.

Temp files start with '.' so nextcloudcmd and the read server ignore them, and
the final file appears in one rename: a sync run never uploads a half-written note.
"""

import hashlib
import os
import re
import uuid
from pathlib import Path, PurePosixPath

MAX_NOTE_CHARS = 200_000
_CONFLICT_COPY = re.compile(r"\(conflicted copy", re.IGNORECASE)
_SAFE_PART = re.compile(r"^[^\x00-\x1f/\\:*?\"<>|]{1,128}$")


class NoteError(Exception):
    pass


class InvalidNotePath(NoteError):
    pass


class NoteExists(NoteError):
    pass


class NoteMissing(NoteError):
    pass


class StaleNote(NoteError):
    def __init__(self, current_sha256: str):
        super().__init__("The note changed since it was read. Read it again and retry.")
        self.current_sha256 = current_sha256


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class NoteWriter:
    def __init__(self, docs_dir: Path):
        self._root = docs_dir.resolve()

    def _target(self, note: str) -> Path:
        rel = PurePosixPath(note.strip())
        if (
            not rel.parts
            or rel.is_absolute()
            or rel.suffix != ".md"
            or any(p in ("", ".", "..") or p.startswith(".") or not _SAFE_PART.match(p) for p in rel.parts)
            or _CONFLICT_COPY.search(rel.name)
        ):
            raise InvalidNotePath(f"Invalid note path: {note!r}. Use a relative path like 'services/nginx.md'.")
        if not self._root.is_dir():
            raise NoteError(f"Docs directory not found: {self._root}")
        path = self._root.joinpath(*rel.parts)
        # Refuse symlinks anywhere on the way: a link could point outside the vault.
        current = self._root
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise InvalidNotePath(f"Invalid note path: {note!r}")
        return path

    @staticmethod
    def _check_size(content: str) -> bytes:
        if len(content) > MAX_NOTE_CHARS:
            raise NoteError(f"Note too large (max {MAX_NOTE_CHARS} characters).")
        return content.encode("utf-8")

    @staticmethod
    def _temp_for(path: Path) -> Path:
        return path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")

    def _write_temp(self, path: Path, data: bytes) -> Path:
        temp = self._temp_for(path)
        with open(temp, "xb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        return temp

    def create(self, note: str, content: str) -> dict:
        path = self._target(note)
        data = self._check_size(content)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._write_temp(path, data)
        try:
            os.link(temp, path)  # atomic and fails if the note already exists
        except FileExistsError as exc:
            raise NoteExists(f"Note already exists: {note}. Read it and update it instead.") from exc
        finally:
            temp.unlink(missing_ok=True)
        return {"file": note, "sha256": _sha256(data), "created": True}

    def update(self, note: str, content: str, expected_sha256: str) -> dict:
        path = self._target(note)
        data = self._check_size(content)
        if not path.is_file():
            raise NoteMissing(f"Note not found: {note}")
        current = _sha256(path.read_bytes())
        if current != expected_sha256.strip().lower():
            raise StaleNote(current)
        temp = self._write_temp(path, data)
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        return {"file": note, "sha256": _sha256(data), "updated": True}
