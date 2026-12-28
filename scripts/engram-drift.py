#!/usr/bin/env python3
"""List Engram memories whose source note in the vault changed, moved or was archived.

    engram export /tmp/engram.json --project homelab
    scripts/engram-drift.py /tmp/engram.json --vault /opt/infra-brain/vault

A memory names its note with a line `fuente: documentacion/...` and may pin its version with
`sha256: <hex>` (the sha256 read_note/list_notes return). Read-only: it changes neither Engram
nor the vault. Run it weekly and review what it lists. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

_SOURCE = re.compile(r"(?im)^\s*\**fuente\**\s*:\s*`?([^`\n]+?\.(?:md|canvas))`?\s*$")
_SHA = re.compile(r"(?im)^\s*\**sha256\**\s*:\s*`?([0-9a-f]{64})`?\s*$")


def _time(text: str) -> float:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def drift(export: dict, vault: Path) -> list[dict]:
    found = []
    for obs in export.get("observations", []):
        content = str(obs.get("content", ""))
        source = _SOURCE.search(content)
        if not source:
            continue
        note = source.group(1).strip()
        path = vault / note
        row = {"id": obs.get("id"), "title": obs.get("title"), "topic_key": obs.get("topic_key"), "fuente": note}
        if "/archivo/" in f"/{note}":
            found.append({**row, "estado": "apunta a una nota archivada"})
        elif not path.is_file():
            found.append({**row, "estado": "la nota ya no existe (movida o archivada)"})
        else:
            pinned = _SHA.search(content)
            current = hashlib.sha256(path.read_bytes()).hexdigest()
            if pinned and pinned.group(1) != current:
                found.append({**row, "estado": "la nota cambió desde que se guardó el recuerdo"})
            elif not pinned and path.stat().st_mtime > _time(str(obs.get("updated_at", ""))) + 60:
                found.append({**row, "estado": "la nota se modificó después del recuerdo (sin sha256 para comprobarlo)"})
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("export", type=Path, help="JSON written by `engram export`")
    parser.add_argument("--vault", type=Path, default=Path("/opt/infra-brain/vault"))
    parser.add_argument("--json", action="store_true", help="JSON instead of a Markdown list")
    args = parser.parse_args(argv)
    rows = drift(json.loads(args.export.read_text(encoding="utf-8")), args.vault)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    elif not rows:
        print("Sin recuerdos a revisar.")
    else:
        print(f"# Recuerdos a revisar ({len(rows)})\n")
        for r in rows:
            print(f"- [{r['id']}] {r['title']} → `{r['fuente']}`: {r['estado']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
