import pytest

from app.vault.reader import MAX_CHARS, VaultError, search_notes


def search_markdown(base, topic):
    """Search `base` as one folder of its parent vault, stripping the folder prefix for terse asserts."""
    result = search_notes(base.parent, base.name, topic)
    prefix = base.name + "/"
    result["files_found"] = [f.removeprefix(prefix) for f in result["files_found"]]
    return result


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_skips_nextcloud_and_obsidian_artifacts(tmp_path):
    _write(tmp_path / "proxmox.md", "real note")
    _write(tmp_path / "proxmox (conflicted copy 2026-10-13 101500).md", "conflict")
    _write(tmp_path / ".obsidian" / "workspace.md", "obsidian state")
    _write(tmp_path / ".trash" / "old.md", "trashed")
    _write(tmp_path / ".~tmp-note.md", "partial upload")

    result = search_markdown(tmp_path, "")

    assert result["files_found"] == ["proxmox.md"]


def test_skips_symlinks_escaping_the_vault(tmp_path):
    outside = tmp_path / "outside.md"
    _write(outside, "secret")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "link.md").symlink_to(outside)

    assert search_markdown(vault, "")["files_found"] == []


def test_matches_by_content_or_filename_case_insensitive(tmp_path):
    _write(tmp_path / "Backups.md", "restic every night")
    _write(tmp_path / "dns" / "pihole.md", "uses BACKUPS volume")
    _write(tmp_path / "other.md", "nothing")

    result = search_markdown(tmp_path, "backups")

    assert result["files_found"] == ["Backups.md", "dns/pihole.md"]


def test_truncates_total_output(tmp_path):
    _write(tmp_path / "a.md", "x" * (MAX_CHARS - 10))
    _write(tmp_path / "b.md", "y" * 100)

    docs = search_markdown(tmp_path, "")["documents"]

    assert len(docs) == 2
    assert docs[0]["truncated"] is False
    assert docs[1]["truncated"] is True
    assert docs[1]["content"].endswith("[... truncated ...]")


def test_missing_directory_raises(tmp_path):
    with pytest.raises(VaultError):
        search_markdown(tmp_path / "missing", "")


def test_returns_paths_from_the_vault_root_including_canvas(tmp_path):
    _write(tmp_path / "documentacion" / "pve.md", "node")
    _write(tmp_path / "documentacion" / "mapa.canvas", '{"nodes": [], "edges": []}')
    _write(tmp_path / "documentacion" / "notes.txt", "ignored")
    _write(tmp_path / "buenas-practicas" / "lxc.md", "other folder")

    result = search_notes(tmp_path, "documentacion", "")

    assert result["files_found"] == ["documentacion/mapa.canvas", "documentacion/pve.md"]
