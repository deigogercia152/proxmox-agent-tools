"""Batches of note writes: all or nothing, one history commit, one sync request."""

import hashlib
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.grants import GrantStore
from app.docs.history import VaultHistory
from app.docs.writer import NoteChange, NoteExists, NoteWriter, StaleNote
from app.main import create_app

KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def git(vault, *args):
    return subprocess.run(["git", *args], cwd=vault, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / "documentacion" / "maquinas").mkdir(parents=True)
    (root / "buenas-practicas").mkdir()
    (root / "documentacion" / "maquinas" / "media.md").write_text("# media\n")
    return root


def test_a_batch_creates_and_updates_every_note_in_one_commit(vault):
    writer = NoteWriter(vault, history=VaultHistory(vault))
    changes = [NoteChange(f"documentacion/cambios/n{i}.md", f"# {i}\n") for i in range(30)]
    changes.append(NoteChange("documentacion/maquinas/media.md", "# media\nnuevo\n", sha("# media\n")))
    result = writer.apply_batch(changes, author="chat claude-code", message="docs: reorganizar")
    assert len(result["notes"]) == 31 and result["commit"]
    assert (vault / "documentacion/cambios/n29.md").read_text() == "# 29\n"
    assert (vault / "documentacion/maquinas/media.md").read_text() == "# media\nnuevo\n"
    log = git(vault, "log", "--format=%an|%s")
    assert log.splitlines()[0] == "chat claude-code|docs: reorganizar"
    files = git(vault, "show", "--name-only", "--format=", "HEAD").split()
    assert len(files) == 31


def test_a_batch_with_one_stale_note_writes_nothing(vault):
    writer = NoteWriter(vault)
    changes = [
        NoteChange("documentacion/nueva.md", "x"),
        NoteChange("documentacion/maquinas/media.md", "y", "0" * 64),
    ]
    with pytest.raises(StaleNote):
        writer.apply_batch(changes)
    assert not (vault / "documentacion/nueva.md").exists()
    assert (vault / "documentacion/maquinas/media.md").read_text() == "# media\n"


def test_a_failure_half_way_restores_the_notes_already_written(vault, monkeypatch):
    writer = NoteWriter(vault)
    changes = [
        NoteChange("documentacion/maquinas/media.md", "changed", sha("# media\n")),
        NoteChange("documentacion/b.md", "b"),
    ]
    real_link = __import__("os").link

    def link(src, dst):
        if str(dst).endswith("b.md"):
            (vault / "documentacion/b.md").write_text("someone else")  # appears between validation and write
        return real_link(src, dst)

    monkeypatch.setattr("app.docs.writer.os.link", link)
    with pytest.raises(NoteExists):
        writer.apply_batch(changes)
    assert (vault / "documentacion/maquinas/media.md").read_text() == "# media\n"


def test_the_same_note_twice_in_a_batch_is_refused(vault):
    with pytest.raises(Exception, match="twice"):
        NoteWriter(vault).apply_batch([NoteChange("documentacion/a.md", "1"), NoteChange("documentacion/a.md", "2")])


def test_changes_from_outside_the_runner_get_their_own_commit(vault):
    history = VaultHistory(vault)
    writer = NoteWriter(vault, history=history)
    writer.create("documentacion/a.md", "a", author="plan 30a24915ec413a27")
    (vault / "documentacion/edited-in-obsidian.md").write_text("by the user")
    writer.create("documentacion/b.md", "b", author="chat claude-code")
    log = git(vault, "log", "--format=%an|%s").splitlines()
    assert log[0] == "chat claude-code|docs: create documentacion/b.md"
    assert "sync: changes from outside the runner" in log[1]
    assert log[2].startswith("plan 30a24915ec413a27|")
    assert git(vault, "show", "--name-only", "--format=", "HEAD").split() == ["documentacion/b.md"]


def test_hidden_sync_files_never_enter_the_history(vault):
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "workspace.json").write_text("{}")
    (vault / "documentacion" / ".sync_abc.db").write_text("db")
    NoteWriter(vault, history=VaultHistory(vault)).create("documentacion/a.md", "a")
    tracked = git(vault, "ls-files").split()
    assert not any(part.startswith(".") for path in tracked for part in path.split("/"))


def test_a_broken_git_never_fails_the_write(vault, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    result = NoteWriter(vault, history=VaultHistory(vault)).create("documentacion/a.md", "a")
    assert result["created"] is True and result["commit"] is None


def test_each_write_touches_the_sync_trigger(vault, tmp_path):
    trigger = tmp_path / "sync" / "request"
    NoteWriter(vault, sync_trigger=trigger).create("documentacion/a.md", "a")
    assert trigger.is_file()


# --- HTTP ---------------------------------------------------------------------------------------


def _client(vault, grants=None):
    return TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), grants=grants or GrantStore()))


def test_the_batch_endpoint_needs_the_chat_grant_for_documentation(vault):
    grants = GrantStore()
    client = _client(vault, grants)
    body = {"items": [{"note": "documentacion/a.md", "content": "a"}], "chat_id": "c"}
    assert client.post("/docs/batch", json=body, headers=AUTH).status_code == 403
    grants.grant("c", 1)
    response = client.post("/docs/batch", json=body, headers=AUTH)
    assert response.status_code == 200 and response.json()["notes"][0]["created"] is True


def test_the_batch_endpoint_needs_confirmation_for_guidelines_even_with_a_grant(vault):
    grants = GrantStore()
    grants.grant("c", 1)
    client = _client(vault, grants)
    items = [{"note": "documentacion/a.md", "content": "a"}, {"note": "buenas-practicas/b.md", "content": "b"}]
    assert client.post("/docs/batch", json={"items": items, "chat_id": "c"}, headers=AUTH).status_code == 403
    assert not (vault / "documentacion/a.md").exists()
    ok = client.post("/docs/batch", json={"items": items, "chat_id": "c", "confirmed": True}, headers=AUTH)
    assert ok.status_code == 200


def test_the_batch_endpoint_reports_a_stale_note_as_conflict(vault):
    grants = GrantStore()
    grants.grant("c", 1)
    body = {"items": [{"note": "documentacion/maquinas/media.md", "content": "x", "expected_sha256": "0" * 64}], "chat_id": "c"}
    assert _client(vault, grants).post("/docs/batch", json=body, headers=AUTH).status_code == 409
