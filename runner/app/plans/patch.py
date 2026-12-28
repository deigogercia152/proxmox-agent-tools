"""Apply a unified diff to a text, strictly: every context and removed line must match.

Used by propose_plan(patch=...) so a revision sends only what changes in the playbook.
A hunk is looked for at its stated line first, then anywhere after the previous hunk;
nothing is applied unless every hunk matches.
"""

from __future__ import annotations

import re

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
MAX_PATCH_CHARS = 200_000


class PatchError(ValueError):
    pass


def _hunks(patch: str) -> list[tuple[int, list[str], list[str]]]:
    hunks: list[tuple[int, list[str], list[str]]] = []
    old: list[str] | None = None
    new: list[str] = []
    start = 0
    for line in patch.splitlines():
        head = _HUNK.match(line)
        if head:
            if old is not None:
                hunks.append((start, old, new))
            start, old, new = int(head.group(1)), [], []
            continue
        if old is None or line.startswith(("--- ", "+++ ", "diff ", "index ")):
            continue
        if line.startswith("\\"):  # "\ No newline at end of file"
            continue
        tag, text = (line[:1], line[1:]) if line else (" ", "")
        if tag == " ":
            old.append(text)
            new.append(text)
        elif tag == "-":
            old.append(text)
        elif tag == "+":
            new.append(text)
        else:
            raise PatchError(f"Unexpected line in the patch: {line[:80]!r}")
    if old is not None:
        hunks.append((start, old, new))
    if not hunks:
        raise PatchError("The patch has no hunks (@@ -a,b +c,d @@).")
    return hunks


def apply_patch(text: str, patch: str) -> str:
    if len(patch) > MAX_PATCH_CHARS:
        raise PatchError("The patch is too large.")
    lines = text.splitlines()
    out: list[str] = []
    cursor = 0
    for number, (start, old, new) in enumerate(_hunks(patch), 1):
        want = max(start - 1, 0) if old else start  # an empty old side inserts after line `start`
        candidates = [want] + [i for i in range(cursor, len(lines) + 1) if i != want]
        at = next((i for i in candidates if i >= cursor and lines[i : i + len(old)] == old), None)
        if at is None:
            raise PatchError(f"Hunk {number} does not match the previous playbook; send the whole playbook instead.")
        out += lines[cursor:at] + new
        cursor = at + len(old)
    out += lines[cursor:]
    return "\n".join(out) + ("\n" if text.endswith("\n") or not text else "")
