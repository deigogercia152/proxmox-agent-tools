"""Atomic note writes into the Obsidian vault synced by nextcloudcmd.

Paths are relative to the vault root and must start with an allowed top folder
(e.g. 'documentacion/servers/pve.md'). Nothing is prefixed silently.

Temp files start with '.' so nextcloudcmd and the read server ignore them, and
the final file appears in one rename: a sync run never uploads a half-written note.

Every write is committed to the vault history (see history.py) with its author (a chat
or a plan), and then touches the sync trigger so vault-sync uploads it right away.
"""

import difflib
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

MAX_NOTE_CHARS = 200_000
MAX_DIFF_LINES = 400
MAX_BATCH = 100
NOTE_SUFFIXES = (".md", ".canvas")
DEFAULT_FOLDERS = ("documentacion", "buenas-practicas")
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


def validate_canvas(content: str) -> None:
    """A JSON Canvas file must be a JSON object with 'nodes' and 'edges' lists."""
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise NoteError(f"Invalid .canvas: not valid JSON ({exc.msg} at line {exc.lineno}).") from exc
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list) or not isinstance(data.get("edges"), list):
        raise NoteError("Invalid .canvas: expected a JSON object with 'nodes' and 'edges' lists.")


class History(Protocol):
    def before_write(self) -> None: ...
    def record(self, paths: list[str], message: str, author: str) -> str | None: ...


@dataclass(frozen=True)
class NoteChange:
    """One note of a batch: a create when expected_sha256 is None, else an update of that exact version."""

    note: str
    content: str
    expected_sha256: str | None = None


class NoteWriter:
    def __init__(
        self,
        vault_dir: Path,
        folders: tuple[str, ...] = DEFAULT_FOLDERS,
        history: History | None = None,
        sync_trigger: Path | None = None,
    ):
        self._root = vault_dir.resolve()
        self._folders = folders
        self._history = history
        self._sync_trigger = sync_trigger

    def _before(self) -> None:
        if self._history is not None:
            self._history.before_write()

    def _after(self, notes: list[str], message: str, author: str) -> dict:
        """Commit the written notes and ask vault-sync to run. Neither can fail the write."""
        extra: dict = {}
        if self._history is not None:
            extra["commit"] = self._history.record(notes, message, author)
        if self._sync_trigger is not None:
            try:
                self._sync_trigger.parent.mkdir(parents=True, exist_ok=True)
                self._sync_trigger.write_text(message[:200] + "\n", encoding="utf-8")
                extra["sync_requested"] = True
            except OSError:
                extra["sync_requested"] = False
        return extra

    def folder_of(self, note: str) -> str:
        """Top folder of a valid note path, e.g. 'buenas-practicas'."""
        return self._relative(note).parts[0]

    def _relative(self, note: str) -> PurePosixPath:
        rel = PurePosixPath(note.strip())
        example = f"'{self._folders[0]}/servers/pve.md'" if self._folders else "'folder/note.md'"
        if (
            not rel.parts
            or rel.is_absolute()
            or rel.suffix not in NOTE_SUFFIXES
            or any(p in ("", ".", "..") or p.startswith(".") or not _SAFE_PART.match(p) for p in rel.parts)
            or _CONFLICT_COPY.search(rel.name)
        ):
            raise InvalidNotePath(
                f"Invalid note path: {note!r}. Use a vault-relative .md or .canvas path like {example}."
            )
        if len(rel.parts) < 2 or rel.parts[0] not in self._folders:
            allowed = ", ".join(f"{f}/" for f in self._folders)
            raise InvalidNotePath(f"Invalid note path: {note!r}. It must start with one of: {allowed}")
        return rel

    def _target(self, note: str) -> Path:
        rel = self._relative(note)
        if not self._root.is_dir():
            raise NoteError(f"Vault directory not found: {self._root}")
        path = self._root.joinpath(*rel.parts)
        # Refuse symlinks anywhere on the way: a link could point outside the vault.
        current = self._root
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise InvalidNotePath(f"Invalid note path: {note!r}")
        return path

    @staticmethod
    def _check_content(path: Path, content: str) -> bytes:
        if len(content) > MAX_NOTE_CHARS:
            raise NoteError(f"Note too large (max {MAX_NOTE_CHARS} characters).")
        if path.suffix == ".canvas":
            validate_canvas(content)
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

    def create(self, note: str, content: str, author: str = "runner") -> dict:
        path = self._target(note)
        data = self._check_content(path, content)
        self._before()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._write_temp(path, data)
        try:
            os.link(temp, path)  # atomic and fails if the note already exists
        except FileExistsError as exc:
            raise NoteExists(f"Note already exists: {note}. Read it and update it instead.") from exc
        finally:
            temp.unlink(missing_ok=True)
        return {"file": note, "sha256": _sha256(data), "created": True, **self._after([note], f"docs: create {note}", author)}

    def update(self, note: str, content: str, expected_sha256: str, author: str = "runner") -> dict:
        path = self._target(note)
        data = self._check_content(path, content)
        if not path.is_file():
            raise NoteMissing(f"Note not found: {note}")
        current = _sha256(path.read_bytes())
        if current != expected_sha256.strip().lower():
            raise StaleNote(current)
        self._before()
        temp = self._write_temp(path, data)
        try:
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        return {"file": note, "sha256": _sha256(data), "updated": True, **self._after([note], f"docs: update {note}", author)}

    def apply_batch(self, changes: list[NoteChange], author: str = "runner", message: str = "") -> dict:
        """Write every change or none: all are validated first, and a failure half-way restores the notes
        already written (created ones removed, updated ones back to their previous bytes)."""
        if not changes:
            raise NoteError("The batch is empty.")
        if len(changes) > MAX_BATCH:
            raise NoteError(f"Too many notes in one batch (max {MAX_BATCH}).")
        notes = [c.note.strip() for c in changes]
        if len(set(notes)) != len(notes):
            raise NoteError("The batch names the same note twice.")
        planned = []
        for change in changes:
            path = self._target(change.note)
            data = self._check_content(path, change.content)
            if change.expected_sha256 is None:
                if path.exists():
                    raise NoteExists(f"Note already exists: {change.note}. Read it and update it instead.")
                planned.append((change, path, data, None))
                continue
            if not path.is_file():
                raise NoteMissing(f"Note not found: {change.note}")
            old = path.read_bytes()
            if _sha256(old) != change.expected_sha256.strip().lower():
                raise StaleNote(_sha256(old))
            planned.append((change, path, data, old))

        self._before()
        done: list[tuple[Path, bytes | None]] = []
        results = []
        try:
            for change, path, data, old in planned:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = self._write_temp(path, data)
                try:
                    if old is None:
                        try:
                            os.link(temp, path)
                        except FileExistsError as exc:  # appeared since validation
                            raise NoteExists(f"Note already exists: {change.note}.") from exc
                    else:
                        if _sha256(path.read_bytes()) != _sha256(old):  # changed since validation
                            raise StaleNote(_sha256(path.read_bytes()))
                        os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
                done.append((path, old))
                results.append({"file": change.note, "sha256": _sha256(data), "created" if old is None else "updated": True})
        except Exception:
            for path, old in reversed(done):
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    temp = self._write_temp(path, old)
                    os.replace(temp, path)
            raise
        summary = message or f"docs: batch of {len(results)} notes"
        return {"notes": results, **self._after(notes, summary, author)}

    def current(self, note: str) -> bytes | None:
        """The note's bytes, or None if it does not exist."""
        path = self._target(note)
        return path.read_bytes() if path.is_file() else None

    def preview(self, note: str, content: str) -> dict:
        """Validate a write and return the unified diff against the current note, without writing."""
        path = self._target(note)
        self._check_content(path, content)
        exists = path.is_file()
        old = path.read_bytes() if exists else b""
        diff = list(
            difflib.unified_diff(
                old.decode("utf-8", errors="replace").splitlines(),
                content.splitlines(),
                fromfile=f"a/{note}" if exists else "/dev/null",
                tofile=f"b/{note}",
                lineterm="",
            )
        )
        truncated = len(diff) > MAX_DIFF_LINES
        return {
            "file": note,
            "folder": self.folder_of(note),
            "exists": exists,
            "current_sha256": _sha256(old) if exists else None,
            "diff": "\n".join(diff[:MAX_DIFF_LINES]) + ("\n[... diff truncated ...]" if truncated else ""),
        }
