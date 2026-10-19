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


def _write(client, note, chat_id=CHAT, content="x"):
    return client.post("/docs/notes", json={"chat_id": chat_id, "note": note, "content": content}, headers=AUTH)


def test_doc_endpoints_require_the_api_key(env):
    client, docs, _ = env
    assert client.post("/docs/grants", json={"chat_id": CHAT}).status_code == 401
    body = {"chat_id": CHAT, "note": "documentacion/a.md", "content": "x"}
    assert client.post("/docs/notes", json=body).status_code == 401
    assert not (docs / "a.md").exists()


def test_writes_are_refused_without_a_chat_grant(env):
    client, docs, _ = env
    response = client.post("/docs/notes", json={"chat_id": CHAT, "note": "documentacion/new.md", "content": "x"}, headers=AUTH)
    assert response.status_code == 403
    assert not (docs / "new.md").exists()


def test_grant_is_per_chat_and_expires(env):
    client, docs, clock = env
    _grant(client, hours=1)
    assert _write(client, "documentacion/a.md", chat_id="chat-2").status_code == 403
    assert _write(client, "documentacion/a.md").status_code == 200
    clock.now += 3601
    assert _write(client, "documentacion/b.md").status_code == 403
    assert not (docs / "b.md").exists()


def test_a_revoked_grant_stops_writes(env):
    client, docs, _ = env
    _grant(client)
    assert client.delete(f"/docs/grants/{CHAT}", headers=AUTH).status_code == 200
    assert _write(client, "documentacion/a.md").status_code == 403
    assert not (docs / "a.md").exists()


def test_create_note_in_subfolder_and_refuse_overwrite(env):
    client, docs, _ = env
    _grant(client)
    body = {"chat_id": CHAT, "note": "documentacion/servers/pve.md", "content": "# pve\n"}
    created = client.post("/docs/notes", json=body, headers=AUTH)
    assert created.status_code == 200
    assert (docs / "servers" / "pve.md").read_bytes() == b"# pve\n"
    assert created.json()["sha256"] == hashlib.sha256(b"# pve\n").hexdigest()
    assert client.post("/docs/notes", json={**body, "content": "other"}, headers=AUTH).status_code == 409
    assert (docs / "servers" / "pve.md").read_bytes() == b"# pve\n"
    # Writes go through a dot-prefixed temp file that must never be left behind for the sync.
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
    assert (docs / "nginx.md").read_bytes() == b"new"


@pytest.mark.parametrize(
    "note",
    [
        pytest.param("documentacion/../escape.md", id="parent-traversal"),
        pytest.param("/etc/x.md", id="absolute"),
        pytest.param(".obsidian/app.md", id="obsidian-config"),
        pytest.param("documentacion/.hidden.md", id="hidden-file"),
        pytest.param("documentacion/notes.txt", id="not-a-note"),
        pytest.param("documentacion/x (conflicted copy 1).md", id="sync-conflict-copy"),
        pytest.param("", id="empty"),
    ],
)
def test_rejects_unsafe_paths(env, note):
    client, _, _ = env
    _grant(client)
    assert _write(client, note).status_code == 422


def test_rejects_symlinked_folders(env, tmp_path):
    client, docs, _ = env
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (docs / "link").symlink_to(outside, target_is_directory=True)
    except OSError:  # Windows without symlink privilege
        pytest.skip("this account cannot create symlinks")
    _grant(client)
    assert _write(client, "documentacion/link/x.md").status_code == 422
    assert not (outside / "x.md").exists()


@pytest.mark.parametrize("note", ["servers/pve.md", "otra-carpeta/x.md", "documentacion.md"])
def test_paths_outside_allowed_folders_are_an_explicit_error(env, note):
    client, docs, _ = env
    _grant(client)
    response = _write(client, note)
    assert response.status_code == 422
    # The error names the allowed folders so the agent can correct the path.
    assert all(folder in response.json()["detail"] for folder in ("documentacion/", "buenas-practicas/"))
    # Never silently prefixed into documentacion/.
    assert not (docs / "servers").exists()


CANVAS = '{"nodes": [{"id": "a", "type": "text", "text": "pve", "x": 0, "y": 0, "width": 100, "height": 50}], "edges": []}'


def test_a_valid_canvas_is_created(env):
    client, docs, _ = env
    _grant(client)
    assert _write(client, "documentacion/mapa.canvas", content=CANVAS).status_code == 200
    assert (docs / "mapa.canvas").read_bytes() == CANVAS.encode()


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("not json", id="not-json"),
        pytest.param('{"nodes": []}', id="no-edges"),
        pytest.param("[1, 2]", id="not-an-object"),
        pytest.param('{"nodes": {}, "edges": []}', id="nodes-not-a-list"),
    ],
)
def test_an_invalid_canvas_update_is_refused_and_keeps_the_file(env, bad):
    client, docs, _ = env
    _grant(client)
    created = _write(client, "documentacion/mapa.canvas", content=CANVAS).json()
    update = {"chat_id": CHAT, "note": "documentacion/mapa.canvas", "content": bad, "expected_sha256": created["sha256"]}
    assert client.put("/docs/notes", json=update, headers=AUTH).status_code == 422
    assert (docs / "mapa.canvas").read_bytes() == CANVAS.encode()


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
    assert (guideline / "docker.md").read_bytes() == b"# Docker\n"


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
