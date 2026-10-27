"""scripts/engram-drift.py finds memories whose source note changed, moved or was archived."""

import hashlib
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "engram-drift.py"
spec = importlib.util.spec_from_file_location("engram_drift", SCRIPT)
engram_drift = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engram_drift)


def test_reports_changed_missing_and_archived_sources_only(tmp_path):
    (tmp_path / "documentacion/maquinas").mkdir(parents=True)
    same = tmp_path / "documentacion/maquinas/1001.md"
    same.write_text("# 1001\n")
    changed = tmp_path / "documentacion/red.md"
    changed.write_text("nuevo")
    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
    export = {"observations": [
        {"id": "1", "title": "Jellyfin en LXC 1001", "content": f"Hecho.\nfuente: documentacion/maquinas/1001.md\nsha256: {sha('# 1001' + chr(10))}"},
        {"id": "2", "title": "DNS fijo", "content": f"**Fuente**: `documentacion/red.md`\nsha256: {sha('viejo')}"},
        {"id": "3", "title": "Ficha borrada", "content": "fuente: documentacion/maquinas/1000.md"},
        {"id": "4", "title": "Archivada", "content": "fuente: documentacion/archivo/2026-10-27/documentacion/x.md"},
        {"id": "5", "title": "Preferencia sin nota", "content": "El usuario no quiere depender del DNS de Cloudflare."},
    ]}  # fmt: skip
    rows = engram_drift.drift(export, tmp_path)
    assert [(r["id"], r["estado"].split()[0]) for r in rows] == [("2", "la"), ("3", "la"), ("4", "apunta")]
    assert "cambió" in rows[0]["estado"] and "no existe" in rows[1]["estado"]
    out = tmp_path / "e.json"
    out.write_text(json.dumps(export))
    assert engram_drift.main([str(out), "--vault", str(tmp_path), "--json"]) == 0
