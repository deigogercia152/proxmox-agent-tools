"""Move, rename and archive vault notes without breaking their links. Nothing is ever deleted.

A move batch is planned first (plan_moves): every source must exist, every destination must
be free, and no destination may share its name with another note, because Obsidian resolves
[[name]] by file name. The plan lists every note whose links change. apply_moves executes a
plan all or nothing: rewritten notes are written, then the files are renamed; a failure puts
everything back.

Links rewritten: [[x]], [[x|alias]], [[x#heading]], ![[x]], path links [[folder/x]] (with or
without .md), and the "file" of JSON Canvas nodes. Markdown links [text](x.md) are not.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .writer import NOTE_SUFFIXES, InvalidNotePath, NoteError, NoteExists, NoteMissing, NoteWriter

MAX_MOVES = 100
ARCHIVE = "archivo"
_WIKILINK = re.compile(r"(!?\[\[)([^\]|#\n]+)((?:#[^\]|\n]*)?(?:\|[^\]\n]*)?\]\])")
_CONFLICT_COPY = re.compile(r"\(conflicted copy", re.IGNORECASE)


@dataclass(frozen=True)
class Move:
    src: str
    dst: str


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stem(path: str) -> str:
    return PurePosixPath(path).stem


def _no_ext(path: str) -> str:
    p = PurePosixPath(path)
    return str(p.with_suffix("")) if p.suffix in NOTE_SUFFIXES else str(p)


class NoteMover:
    def __init__(self, writer: NoteWriter, archive_folder: str | None = None):
        self._w = writer
        self._root = writer._root
        self._folders = writer._folders
        # Archive inside a synced folder: vault-sync only syncs the top folders (docs/deploy.md).
        self._archive = archive_folder or f"{self._folders[0]}/{ARCHIVE}"

    # --- planning -------------------------------------------------------------------------------

    def _notes(self) -> list[str]:
        found = []
        for folder in self._folders:
            base = self._root / folder
            if not base.is_dir():
                continue
            for path in base.rglob("*"):
                rel = path.relative_to(self._root)
                if (
                    path.suffix in NOTE_SUFFIXES
                    and path.is_file()
                    and not path.is_symlink()
                    and not any(part.startswith(".") for part in rel.parts)
                    and not _CONFLICT_COPY.search(path.name)
                ):
                    found.append(rel.as_posix())
        return sorted(found)

    def archive_moves(self, notes: list[str], date: str) -> list[Move]:
        """documentacion/x/y.md -> documentacion/archivo/<date>/documentacion/x/y.md (the original path is kept)."""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise NoteError("Invalid archive date.")
        moves = []
        for note in notes:
            note = note.strip()
            if note.startswith(self._archive + "/"):
                raise NoteError(f"Already archived: {note}")
            moves.append(Move(note, f"{self._archive}/{date}/{note}"))
        return moves

    def _rewrite_target(
        self, target: str, mapping: dict[str, tuple[str, str]], stems: dict[str, tuple[str, str]]
    ) -> str | None:
        """New link target for `target`, or None if it does not point at a moved note."""
        text = target.strip()
        bare = _no_ext(text)
        ext = text[len(bare):]
        if "/" not in bare:
            moved = stems.get(bare.lower())
            # [[x.canvas]] is another file than a moved x.md: only a link without extension or with the same one.
            if moved is None or (ext and ext != moved[1]):
                return None
            return None if moved[0] == bare else moved[0] + ext
        # Path link: match it as a suffix of a moved note's old path (the user's Obsidian vault root may differ).
        for old, (new, suffix) in mapping.items():
            if ext and ext != suffix:
                continue
            if old == bare or old.endswith("/" + bare):
                prefix = old[: len(old) - len(bare)]
                rel = new[len(prefix):] if new.startswith(prefix) else new
                return None if rel == bare else rel + ext
        return None

    def _rewrite(self, note: str, text: str, mapping: dict, stems: dict) -> tuple[str, int]:
        if note.endswith(".canvas"):
            try:
                data = json.loads(text)
            except ValueError:
                return text, 0
            count = 0
            for node in data.get("nodes", []) if isinstance(data, dict) else []:
                if isinstance(node, dict) and isinstance(node.get("file"), str):
                    new = self._rewrite_target(node["file"], mapping, stems)
                    if new is not None:
                        node["file"], count = new, count + 1
            return (json.dumps(data, ensure_ascii=False, indent="\t") if count else text), count

        count = 0

        def replace(match: re.Match) -> str:
            nonlocal count
            new = self._rewrite_target(match.group(2), mapping, stems)
            if new is None:
                return match.group(0)
            count += 1
            return match.group(1) + new + match.group(3)

        return _WIKILINK.sub(replace, text), count

    def plan(self, moves: list[Move]) -> dict:
        if not moves:
            raise NoteError("No notes to move.")
        if len(moves) > MAX_MOVES:
            raise NoteError(f"Too many notes in one move (max {MAX_MOVES}).")
        srcs = [m.src.strip() for m in moves]
        dsts = [m.dst.strip() for m in moves]
        if len(set(srcs)) != len(srcs) or len(set(dsts)) != len(dsts):
            raise NoteError("A note appears twice in the move.")
        if set(srcs) & set(dsts):
            raise NoteError("A destination is also a source; move in two steps.")
        sources: dict[str, bytes] = {}
        for src, dst in zip(srcs, dsts):
            src_path, dst_path = self._w._target(src), self._w._target(dst)
            if PurePosixPath(src).suffix != PurePosixPath(dst).suffix:
                raise InvalidNotePath(f"{src} -> {dst} changes the file type.")
            if not src_path.is_file():
                raise NoteMissing(f"Note not found: {src}")
            if dst_path.exists():
                raise NoteExists(f"Destination already exists: {dst}")
            sources[src] = src_path.read_bytes()

        existing = self._notes()
        remaining = [n for n in existing if n not in sources]
        taken = {_stem(n).lower(): n for n in remaining}
        for dst in dsts:
            other = taken.get(_stem(dst).lower())
            if other is not None:
                raise NoteError(f"[[{_stem(dst)}]] would be ambiguous: {other} already has that name. Choose another name.")
            taken[_stem(dst).lower()] = dst

        mapping = {_no_ext(s): (_no_ext(d), PurePosixPath(s).suffix) for s, d in zip(srcs, dsts)}
        stems = {_stem(s).lower(): (_stem(d), PurePosixPath(s).suffix) for s, d in zip(srcs, dsts)}
        rewrites = []
        for note in existing:
            data = sources.get(note) or (self._root / note).read_bytes()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            new_text, count = self._rewrite(note, text, mapping, stems)
            if count:
                final = dsts[srcs.index(note)] if note in sources else note
                rewrites.append({"note": note, "written_as": final, "links": count, "sha256": _sha(data), "content": new_text})
        folders = {PurePosixPath(p).parts[0] for p in srcs + dsts + [r["note"] for r in rewrites]}
        return {
            "moves": [{"src": s, "dst": d, "sha256": _sha(sources[s])} for s, d in zip(srcs, dsts)],
            "rewrites": rewrites,
            "folders": sorted(folders),
        }

    @staticmethod
    def summary(plan: dict) -> dict:
        """The plan without note contents: what a preview shows and what must not change before the move."""
        return {
            "moves": plan["moves"],
            "rewrites": [{k: r[k] for k in ("note", "written_as", "links", "sha256")} for r in plan["rewrites"]],
            "folders": plan["folders"],
        }

    # --- execution ------------------------------------------------------------------------------

    def apply(self, moves: list[Move], author: str = "runner", message: str = "") -> dict:
        plan = self.plan(moves)
        self._w._before()
        written: list[tuple[Path, bytes]] = []
        renamed: list[tuple[Path, Path]] = []
        try:
            for rewrite in plan["rewrites"]:
                path = self._root / rewrite["note"]
                old = path.read_bytes()
                if _sha(old) != rewrite["sha256"]:
                    raise NoteError(f"{rewrite['note']} changed while moving; nothing was moved.")
                temp = self._w._write_temp(path, rewrite["content"].encode("utf-8"))
                os.replace(temp, path)
                written.append((path, old))
            for move in plan["moves"]:
                src, dst = self._root / move["src"], self._root / move["dst"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(src, dst)  # fails if the destination appeared meanwhile
                except FileExistsError as exc:
                    raise NoteExists(f"Destination already exists: {move['dst']}") from exc
                os.unlink(src)
                renamed.append((src, dst))
        except Exception:
            for src, dst in reversed(renamed):
                os.link(dst, src)
                os.unlink(dst)
            for path, old in reversed(written):
                temp = self._w._write_temp(path, old)
                os.replace(temp, path)
            raise
        paths = [m["src"] for m in plan["moves"]] + [m["dst"] for m in plan["moves"]] + [r["note"] for r in plan["rewrites"]]
        text = message or f"docs: move {len(plan['moves'])} notes"
        return {**self.summary(plan), **self._w._after(sorted(set(paths)), text, author)}
