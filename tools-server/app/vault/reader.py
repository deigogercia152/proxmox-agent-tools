"""Read access to the Obsidian vault synced by nextcloudcmd.

Every path returned or accepted is relative to the vault root and starts with its
top folder, e.g. 'documentacion/servers/pve.md', exactly as the write tools expect it.
"""

import hashlib
import json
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


def search_notes(vault: Path, folder: str, topic: str, skip: str = "") -> dict:
    """Return the .md and .canvas notes under `vault/folder` that match `topic`, leaving out the subfolder `skip`."""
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
        if skip and rel.is_relative_to(Path(folder) / skip):
            continue
        try:
            text, digest = _load(path)
        except (OSError, UnicodeDecodeError):
            continue
        if topic_l and topic_l not in text.lower() and topic_l not in str(rel).lower():
            continue
        truncated = used + len(text) > MAX_CHARS
        if truncated:
            text = text[: max(0, MAX_CHARS - used)] + "\n[... truncated ...]"
        # No sha256 for a cut note: an update built on its partial text would drop the rest of it.
        results.append({"file": rel.as_posix(), "sha256": None if truncated else digest, "truncated": truncated, "content": text})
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


MAX_LISTED = 2000
_WIKILINK = re.compile(r"!?\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
_SCALAR_KEYS = ("tipo", "type", "estado", "fecha", "date", "revisado")
_LIST_KEYS = ("tags", "maquinas", "machines")


def _frontmatter(text: str) -> dict:
    """Tiny YAML frontmatter reader: `key: value`, `key: [a, b]` and `- item` lists. Enough for an index."""
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---", 4)
    if end < 0:
        return {}
    meta: dict = {}
    key = None
    for line in text[4:end].splitlines():
        item = re.match(r"^\s+-\s*(.*)$", line)
        if item and key is not None:
            meta.setdefault(key, [])
            if isinstance(meta[key], list):
                meta[key].append(item.group(1).strip().strip("\"'"))
            continue
        pair = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not pair:
            continue
        key, value = pair.group(1), pair.group(2).strip()
        if value.startswith("[") and value.endswith("]"):
            meta[key] = [v.strip().strip("\"'") for v in value[1:-1].split(",") if v.strip()]
        elif value:
            meta[key] = value.strip("\"'")
    return meta


def _details(path: Path, text: str) -> dict:
    if path.suffix == ".canvas":
        try:
            nodes = json.loads(text).get("nodes", [])
        except (ValueError, AttributeError):
            nodes = []
        files = sorted({n["file"] for n in nodes if isinstance(n, dict) and isinstance(n.get("file"), str)})
        return {"title": path.stem, "links": files}
    meta = _frontmatter(text)
    title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), path.stem)
    picked = {k: meta[k] for k in _SCALAR_KEYS + _LIST_KEYS if k in meta}
    links = sorted({m.group(1).strip() for m in _WIKILINK.finditer(text)})
    return {"title": title, **picked, "links": links}


def list_notes(vault: Path, folders: tuple[str, ...], prefix: str, details: bool = False) -> dict:
    """Every note under `prefix` with path, sha256, mtime and size, never the content.

    With details, also its title, the frontmatter fields an index needs and its outgoing wikilinks.
    """
    root = vault.resolve()
    rel = PurePosixPath(prefix.strip().strip("/")) if prefix.strip().strip("/") else None
    if rel is not None and (rel.is_absolute() or ".." in rel.parts or rel.parts[0] not in folders):
        allowed = ", ".join(f"{f}/" for f in folders)
        raise VaultNotFound(f"Unknown prefix: {prefix}. It must start with one of: {allowed}")
    bases = [root.joinpath(*rel.parts)] if rel is not None else [root / f for f in folders]
    notes = []
    for base in bases:
        candidates = [base] if base.is_file() else sorted(base.rglob("*")) if base.is_dir() else []
        for path in candidates:
            if path.suffix not in NOTE_SUFFIXES or not is_visible_note(root, path):
                continue
            data = path.read_bytes()
            entry = {
                "file": path.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "mtime": int(path.stat().st_mtime),
                "size": len(data),
            }
            if details:
                entry.update(_details(path, data.decode("utf-8", errors="replace")))
            notes.append(entry)
            if len(notes) >= MAX_LISTED:
                return {"prefix": prefix, "count": len(notes), "truncated": True, "notes": notes}
    return {"prefix": prefix, "count": len(notes), "truncated": False, "notes": notes}
