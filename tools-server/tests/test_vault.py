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

    assert search_markdown(tmp_path, "")["files_found"] == ["proxmox.md"]


def test_skips_symlinks_escaping_the_vault(tmp_path):
    outside = tmp_path / "outside.md"
    _write(outside, "secret")
    vault = tmp_path / "vault"
    vault.mkdir()
    try:
        (vault / "link.md").symlink_to(outside)
    except OSError:  # Windows without the symlink privilege
        pytest.skip("creating symlinks is not permitted here")

    result = search_markdown(vault, "")

    assert result["files_found"] == []
    assert "secret" not in str(result)


def test_matches_topic_in_content_or_path_ignoring_case(tmp_path):
    _write(tmp_path / "Backups.md", "restic every night")
    _write(tmp_path / "dns" / "pihole.md", "uses BACKUPS volume")
    _write(tmp_path / "other.md", "nothing")

    result = search_markdown(tmp_path, "backups")

    assert set(result["files_found"]) == {"Backups.md", "dns/pihole.md"}


def test_total_output_is_capped_and_the_cut_note_is_flagged(tmp_path):
    _write(tmp_path / "a.md", "x" * (MAX_CHARS - 10))
    _write(tmp_path / "b.md", "y" * 100)

    docs = {d["file"].rsplit("/", 1)[-1]: d for d in search_markdown(tmp_path, "")["documents"]}

    assert docs["a.md"]["truncated"] is False
    assert docs["b.md"]["truncated"] is True
    assert docs["b.md"]["content"].count("y") == 10  # only what fits in the budget
    # A cut note has no sha256: an update built on its partial text would drop the rest of the note.
    assert docs["a.md"]["sha256"] and docs["b.md"]["sha256"] is None


def test_missing_folder_is_an_error(tmp_path):
    with pytest.raises(VaultError):
        search_markdown(tmp_path / "missing", "")


def test_returns_vault_root_paths_for_md_and_canvas_only(tmp_path):
    _write(tmp_path / "documentacion" / "pve.md", "node")
    _write(tmp_path / "documentacion" / "mapa.canvas", '{"nodes": [], "edges": []}')
    _write(tmp_path / "documentacion" / "notes.txt", "ignored")
    _write(tmp_path / "buenas-practicas" / "lxc.md", "other folder")

    result = search_notes(tmp_path, "documentacion", "")

    assert set(result["files_found"]) == {"documentacion/mapa.canvas", "documentacion/pve.md"}
