"""list_notes: paths, hashes and metadata without content; an index for the AI."""

import hashlib

import pytest

from app.vault.reader import VaultNotFound, list_notes

FOLDERS = ("documentacion", "buenas-practicas")
SHEET = """---
tipo: maquina
estado: activo
maquinas: [1001, 105]
tags:
  - lxc
  - media
---
# 1001 - jellyfin

Ver [[2026-10-26-corte-jellyfin-lxc|el corte]] y [[overview#Red]]. Secreto: password=hunter2
"""


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "documentacion/maquinas").mkdir(parents=True)
    (tmp_path / "buenas-practicas").mkdir()
    (tmp_path / "documentacion/maquinas/1001 - jellyfin.md").write_text(SHEET)
    (tmp_path / "documentacion/overview.canvas").write_text('{"nodes": [{"type": "file", "file": "documentacion/overview.md"}], "edges": []}')
    (tmp_path / "documentacion/.obsidian").mkdir()
    (tmp_path / "documentacion/.obsidian/x.md").write_text("hidden")
    (tmp_path / "documentacion/maquinas/a (conflicted copy 2026-10-27).md").write_text("conflict")
    (tmp_path / "buenas-practicas/documentacion.md").write_text("# Reglas")
    return tmp_path


def test_lists_every_visible_note_with_hash_and_size_but_no_content(vault):
    result = list_notes(vault, FOLDERS, "")
    files = [n["file"] for n in result["notes"]]
    assert files == ["documentacion/maquinas/1001 - jellyfin.md", "documentacion/overview.canvas", "buenas-practicas/documentacion.md"]
    sheet = result["notes"][0]
    assert sheet["sha256"] == hashlib.sha256(SHEET.encode()).hexdigest() and sheet["size"] == len(SHEET.encode())
    assert "hunter2" not in str(result) and "content" not in sheet


def test_a_prefix_narrows_the_list(vault):
    assert [n["file"] for n in list_notes(vault, FOLDERS, "documentacion/maquinas/")["notes"]] == [
        "documentacion/maquinas/1001 - jellyfin.md"
    ]


def test_details_give_title_frontmatter_and_links_for_an_index(vault):
    sheet, canvas = list_notes(vault, FOLDERS, "documentacion", details=True)["notes"]
    assert sheet["title"] == "1001 - jellyfin" and sheet["tipo"] == "maquina" and sheet["estado"] == "activo"
    assert sheet["maquinas"] == ["1001", "105"] and sheet["tags"] == ["lxc", "media"]
    assert sheet["links"] == ["2026-10-26-corte-jellyfin-lxc", "overview"]
    assert canvas["links"] == ["documentacion/overview.md"]
    assert "hunter2" not in str(sheet)


@pytest.mark.parametrize("prefix", ["../etc", "/etc", "otra", "documentacion/../.."])
def test_prefixes_outside_the_vault_folders_are_refused(vault, prefix):
    with pytest.raises(VaultNotFound):
        list_notes(vault, FOLDERS, prefix)
