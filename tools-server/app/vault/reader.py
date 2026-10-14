"""Read access to the Obsidian vault synced by nextcloudcmd.

Every path returned or accepted is relative to the vault root and starts with its
top folder, e.g. 'documentacion/servers/pve.md', exactly as the write tools expect it.
"""

import hashlib
import re
from pathlib import Path, PurePosixPath

MAX_CHARS = 20_000
MAX_NOTE_CHARS = 200_000
NOTE_SUFFIXES = (".md", ".canvas")

# Nextcloud names conflicts like "note (conflicted copy 2026-10-13 101500).md".
_CONFLICT_COPY = re.compile(r"\(conflicted copy", re.IGNORECASE)


class VaultError(Exception):
    pass


class VaultNotFound(VaultError):
    pass


def is_visible_note(root: Path, path: Path) -> bool:
    """True for real notes; False for sync artifacts, hidden files and escapes."""
    rel = path.relative_to(root)
    # Hidden parts cover .obsidian, .trash, .sync_*.db, .nextcloudsync.log, temp files.
    if any(part.startswith(".") for part in rel.parts):
        return False
    if _CONFLICT_COPY.search(path.name):
        return False
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        return False
    return path.is_file()


def _load(path: Path) -> tuple[str, str]:
    """Return (text, sha256). The hash covers the raw bytes, exactly as the executor checks it."""
    data = path.read_bytes()
    return data.decode("utf-8"), hashlib.sha256(data).hexdigest()


def search_notes(vault: Path, folder: str, topic: str) -> dict:
    """Return the .md and .canvas notes under `vault/folder` that match `topic`."""
    base = vault / folder
    if not base.is_dir():
        raise VaultNotFound(f"Directory not found: {folder}/")

    root = vault.resolve()
    topic_l = topic.strip().lower()
    results, used = [], 0

    paths = sorted(p for p in base.resolve().rglob("*") if p.suffix in NOTE_SUFFIXES)
    for path in paths:
        if not is_visible_note(root, path):
            continue
        rel = path.relative_to(root)
        try:
            text, digest = _load(path)
        except (OSError, UnicodeDecodeError):
            continue
        if topic_l and topic_l not in text.lower() and topic_l not in str(rel).lower():
            continue
        truncated = used + len(text) > MAX_CHARS
        if truncated:
            text = text[: max(0, MAX_CHARS - used)] + "\n[... truncated ...]"
        results.append({"file": rel.as_posix(), "sha256": digest, "truncated": truncated, "content": text})
        used += len(text)
        if used >= MAX_CHARS:
            break

    return {
        "topic_searched": topic,
        "files_found": [r["file"] for r in results],
        "documents": results,
    }


def read_note(vault: Path, folders: tuple[str, ...], note: str) -> dict:
    """Return one full note by its vault-relative path (e.g. 'documentacion/services/nginx.md')."""
    root = vault.resolve()
    rel = PurePosixPath(note.strip())
    if rel.is_absolute() or ".." in rel.parts or rel.suffix not in NOTE_SUFFIXES:
        raise VaultNotFound(f"Note not found: {note}. Paths are vault-relative .md or .canvas files.")
    if len(rel.parts) < 2 or rel.parts[0] not in folders:
        allowed = ", ".join(f"{f}/" for f in folders)
        raise VaultNotFound(f"Note not found: {note}. Paths must start with one of: {allowed}")
    path = root.joinpath(*rel.parts)
    if not path.exists() or not is_visible_note(root, path):
        raise VaultNotFound(f"Note not found: {note}")
    text, digest = _load(path)
    if len(text) > MAX_NOTE_CHARS:
        raise VaultError(f"Note too large to read in one call: {note}")
    return {"file": rel.as_posix(), "sha256": digest, "content": text}
