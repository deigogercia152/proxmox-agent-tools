import hashlib

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.grants import GrantStore
from app.main import create_app

KEY = "e" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}
CHAT = "chat-1"


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    vault = tmp_path / "vault"
    docs = vault / "documentacion"
    docs.mkdir(parents=True)
    (vault / "buenas-practicas").mkdir()
    (docs / "nginx.md").write_bytes(b"old\r\n")
    clock = Clock()
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), grants=GrantStore(clock)))
    return client, docs, clock


def _grant(client, hours=8):
    return client.post("/docs/grants", json={"chat_id": CHAT, "hours": hours}, headers=AUTH)


def test_requires_api_key(env):
    client, _, _ = env
    assert client.post("/docs/grants", json={"chat_id": CHAT}).status_code == 401


def test_writes_are_refused_without_a_chat_grant(env):
    client, docs, _ = env
    response = client.post("/docs/notes", json={"chat_id": CHAT, "note": "documentacion/new.md", "content": "x"}, headers=AUTH)
    assert response.status_code == 403
    assert not (docs / "new.md").exists()


def test_grant_is_per_chat_and_expires(env):
    client, _, clock = env
    _grant(client, hours=1)
    other = client.post("/docs/notes", json={"chat_id": "chat-2", "note": "documentacion/a.md", "content": "x"}, headers=AUTH)
    assert other.status_code == 403
    assert client.get(f"/docs/grants/{CHAT}", headers=AUTH).json()["expires_at"] == 1_000.0 + 3600
    clock.now += 3601
    assert client.get(f"/docs/grants/{CHAT}", headers=AUTH).json()["expires_at"] is None


def test_create_note_in_subfolder_and_refuse_overwrite(env):
    client, docs, _ = env
    _grant(client)
    body = {"chat_id": CHAT, "note": "documentacion/servers/pve.md", "content": "# pve\n"}
    created = client.post("/docs/notes", json=body, headers=AUTH)
    assert created.status_code == 200
    assert (docs / "servers" / "pve.md").read_text(encoding="utf-8") == "# pve\n"
    assert created.json()["sha256"] == hashlib.sha256(b"# pve\n").hexdigest()
    assert client.post("/docs/notes", json=body, headers=AUTH).status_code == 409
    assert not [p for p in (docs / "servers").iterdir() if p.name.startswith(".")]


def test_update_requires_current_hash(env):
    client, docs, _ = env
    _grant(client)
    stale = client.put(
        "/docs/notes",
        json={"chat_id": CHAT, "note": "documentacion/nginx.md", "content": "new", "expected_sha256": "0" * 64},
        headers=AUTH,
    )
    assert stale.status_code == 409
    current = stale.json()["detail"]["current_sha256"]
    assert current == hashlib.sha256(b"old\r\n").hexdigest()
    assert (docs / "nginx.md").read_bytes() == b"old\r\n"

    ok = client.put(
        "/docs/notes",
        json={"chat_id": CHAT, "note": "documentacion/nginx.md", "content": "new", "expected_sha256": current},
        headers=AUTH,
    )
    assert ok.status_code == 200
    assert (docs / "nginx.md").read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize(
    "note",
    [
        "documentacion/../escape.md",
        "/etc/x.md",
        ".obsidian/app.md",
        "documentacion/.hidden.md",
        "documentacion/notes.txt",
        "documentacion/x (conflicted copy 1).md",
        "",
    ],
)
def test_rejects_unsafe_paths(env, note):
    client, _, _ = env
    _grant(client)
    response = client.post("/docs/notes", json={"chat_id": CHAT, "note": note, "content": "x"}, headers=AUTH)
    assert response.status_code == 422


def test_rejects_symlinked_folders(env, tmp_path):
    client, docs, _ = env
    outside = tmp_path / "outside"
    outside.mkdir()
    (docs / "link").symlink_to(outside)
    _grant(client)
    body = {"chat_id": CHAT, "note": "documentacion/link/x.md", "content": "x"}
    response = client.post("/docs/notes", json=body, headers=AUTH)
    assert response.status_code == 422
    assert not (outside / "x.md").exists()


@pytest.mark.parametrize("note", ["servers/pve.md", "otra-carpeta/x.md", "documentacion.md"])
def test_paths_outside_allowed_folders_are_an_explicit_error(env, note):
    client, docs, _ = env
    _grant(client)
    response = client.post("/docs/notes", json={"chat_id": CHAT, "note": note, "content": "x"}, headers=AUTH)
    assert response.status_code == 422
    assert "documentacion/, buenas-practicas/" in response.json()["detail"]
    # Never silently prefixed into documentacion/.
    assert not (docs / "servers").exists()


CANVAS = '{"nodes": [{"id": "a", "type": "text", "text": "pve", "x": 0, "y": 0, "width": 100, "height": 50}], "edges": []}'


def test_canvas_create_update_and_validation(env):
    client, docs, _ = env
    _grant(client)
    body = {"chat_id": CHAT, "note": "documentacion/mapa.canvas", "content": CANVAS}
    created = client.post("/docs/notes", json=body, headers=AUTH)
    assert created.status_code == 200
    assert (docs / "mapa.canvas").read_text(encoding="utf-8") == CANVAS

    for bad in ("not json", '{"nodes": []}', '[1, 2]', '{"nodes": {}, "edges": []}'):
        update = {**body, "content": bad, "expected_sha256": created.json()["sha256"]}
        assert client.put("/docs/notes", json=update, headers=AUTH).status_code == 422
    assert (docs / "mapa.canvas").read_text(encoding="utf-8") == CANVAS


def test_guidelines_need_diff_confirmation_not_a_chat_grant(env):
    client, docs, _ = env
    _grant(client)
    guideline = docs.parent / "buenas-practicas"
    body = {"chat_id": CHAT, "note": "buenas-practicas/docker.md", "content": "# Docker\n"}

    refused = client.post("/docs/notes", json=body, headers=AUTH)
    assert refused.status_code == 403
    assert not (guideline / "docker.md").exists()

    preview = client.post("/docs/preview", json={"note": body["note"], "content": body["content"]}, headers=AUTH).json()
    assert preview["needs_diff_confirmation"] is True
    assert preview["exists"] is False
    assert "+# Docker" in preview["diff"]

    assert client.post("/docs/notes", json={**body, "confirmed": True}, headers=AUTH).status_code == 200
    assert (guideline / "docker.md").read_text(encoding="utf-8") == "# Docker\n"


def test_confirmed_flag_does_not_replace_the_chat_grant_for_docs(env):
    client, docs, _ = env
    body = {"chat_id": CHAT, "note": "documentacion/x.md", "content": "x", "confirmed": True}
    assert client.post("/docs/notes", json=body, headers=AUTH).status_code == 403
    assert not (docs / "x.md").exists()


def test_preview_shows_diff_against_current_note(env):
    client, _, _ = env
    preview = client.post("/docs/preview", json={"note": "documentacion/nginx.md", "content": "new\n"}, headers=AUTH).json()
    assert preview["exists"] is True
    assert preview["needs_diff_confirmation"] is False
    assert "-old" in preview["diff"] and "+new" in preview["diff"]
