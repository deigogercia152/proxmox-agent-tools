"""Moving and archiving notes keeps every link working; nothing is deleted."""

import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.grants import GrantStore
from app.docs.history import VaultHistory
from app.docs.moves import Move, NoteMover
from app.docs.writer import NoteError, NoteExists, NoteWriter
from app.main import create_app

KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}

JELLYFIN = "---\ntipo: maquina\n---\n# 1001 - jellyfin\nVer [[overview]].\n"
CHANGE = (
    "# Corte\n[[1001 - jellyfin]], [[1001 - jellyfin|la ficha]], [[1001 - jellyfin#Red]], ![[1001 - jellyfin]],\n"
    "[[maquinas/1001 - jellyfin]], [[documentacion/maquinas/1001 - jellyfin.md|ruta]] y [[otra nota]].\n"
)
CANVAS = {"nodes": [{"id": "1", "type": "file", "file": "documentacion/maquinas/1001 - jellyfin.md"}, {"id": "2", "type": "text", "text": "x"}], "edges": []}


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    (root / "documentacion/maquinas").mkdir(parents=True)
    (root / "documentacion/cambios").mkdir()
    (root / "buenas-practicas").mkdir()
    (root / "documentacion/maquinas/1001 - jellyfin.md").write_text(JELLYFIN)
    (root / "documentacion/cambios/2026-10-26-corte.md").write_text(CHANGE)
    (root / "documentacion/overview.md").write_text("# Overview\n[[1001 - jellyfin]]\n")
    (root / "documentacion/overview.canvas").write_text(json.dumps(CANVAS))
    (root / "documentacion/otra nota.md").write_text("x")
    return root


def mover(vault, history=False):
    return NoteMover(NoteWriter(vault, history=VaultHistory(vault) if history else None))


def test_renaming_a_note_rewrites_every_kind_of_link_to_it(vault):
    mover(vault).apply([Move("documentacion/maquinas/1001 - jellyfin.md", "documentacion/maquinas/1001 - jellyfin-lxc.md")])
    assert not (vault / "documentacion/maquinas/1001 - jellyfin.md").exists()
    assert (vault / "documentacion/maquinas/1001 - jellyfin-lxc.md").read_text() == JELLYFIN
    change = (vault / "documentacion/cambios/2026-10-26-corte.md").read_text()
    assert change == (
        "# Corte\n[[1001 - jellyfin-lxc]], [[1001 - jellyfin-lxc|la ficha]], [[1001 - jellyfin-lxc#Red]], ![[1001 - jellyfin-lxc]],\n"
        "[[maquinas/1001 - jellyfin-lxc]], [[documentacion/maquinas/1001 - jellyfin-lxc.md|ruta]] y [[otra nota]].\n"
    )
    canvas = json.loads((vault / "documentacion/overview.canvas").read_text())
    assert canvas["nodes"][0]["file"] == "documentacion/maquinas/1001 - jellyfin-lxc.md"
    assert canvas["nodes"][1] == CANVAS["nodes"][1]


def test_moving_to_another_folder_keeps_name_links_and_fixes_path_links(vault):
    plan = mover(vault).apply([Move("documentacion/maquinas/1001 - jellyfin.md", "documentacion/maquinas/lxc/1001 - jellyfin.md")])
    change = (vault / "documentacion/cambios/2026-10-26-corte.md").read_text()
    assert "[[1001 - jellyfin]]" in change  # resolved by name: unchanged
    assert "[[maquinas/lxc/1001 - jellyfin]]" in change
    assert "[[documentacion/maquinas/lxc/1001 - jellyfin.md|ruta]]" in change
    assert {r["note"] for r in plan["rewrites"]} == {"documentacion/cambios/2026-10-26-corte.md", "documentacion/overview.canvas"}


def test_a_note_moved_together_with_the_note_it_links_to_is_rewritten_too(vault):
    mover(vault).apply([
        Move("documentacion/overview.md", "documentacion/indice.md"),
        Move("documentacion/maquinas/1001 - jellyfin.md", "documentacion/maquinas/1001 - media-lxc.md"),
    ])  # fmt: skip
    assert "[[indice]]" in (vault / "documentacion/maquinas/1001 - media-lxc.md").read_text()
    assert "[[1001 - media-lxc]]" in (vault / "documentacion/indice.md").read_text()


def test_a_destination_name_that_would_make_links_ambiguous_is_refused(vault):
    with pytest.raises(NoteError, match="ambiguous"):
        mover(vault).plan([Move("documentacion/otra nota.md", "documentacion/cambios/overview.md")])


@pytest.mark.parametrize(
    "src,dst,error",
    [
        ("documentacion/no-existe.md", "documentacion/x.md", Exception),
        ("documentacion/otra nota.md", "documentacion/overview.md", NoteExists),
        ("documentacion/otra nota.md", "documentacion/x.canvas", Exception),
        ("documentacion/otra nota.md", "../fuera.md", Exception),
    ],
)
def test_invalid_moves_change_nothing(vault, src, dst, error):
    before = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    with pytest.raises(error):
        mover(vault).apply([Move(src, dst)])
    assert {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()} == before


def test_a_failure_while_renaming_puts_everything_back(vault, monkeypatch):
    before = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    real_link = __import__("os").link
    calls = []

    def link(src, dst):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError("disk full")
        return real_link(src, dst)

    monkeypatch.setattr("app.docs.moves.os.link", link)
    with pytest.raises(OSError):
        mover(vault).apply([
            Move("documentacion/overview.md", "documentacion/indice.md"),
            Move("documentacion/maquinas/1001 - jellyfin.md", "documentacion/maquinas/1001 - media-lxc.md"),
        ])  # fmt: skip
    assert {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()} == before


def test_archive_keeps_the_original_path_under_a_dated_folder_and_deletes_nothing(vault):
    m = mover(vault, history=True)
    moves = m.archive_moves(["documentacion/otra nota.md"], "2026-10-27")
    assert moves == [Move("documentacion/otra nota.md", "documentacion/archivo/2026-10-27/documentacion/otra nota.md")]
    result = m.apply(moves, author="chat claude-code", message="docs: archivar")
    assert (vault / "documentacion/archivo/2026-10-27/documentacion/otra nota.md").read_text() == "x"
    assert "[[otra nota]]" in (vault / "documentacion/cambios/2026-10-26-corte.md").read_text()  # same name: still resolves
    assert result["commit"]
    renames = subprocess.run(["git", "show", "-M", "--name-status", "--format=", "HEAD"], cwd=vault, capture_output=True, text=True).stdout
    assert renames.startswith("R100")


def test_moves_over_http_need_the_grant_and_confirmation_for_guidelines(vault):
    grants = GrantStore()
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), grants=grants))
    preview = client.post("/docs/moves/preview", json={"archive": ["documentacion/otra nota.md"]}, headers=AUTH).json()
    assert preview["moves"][0]["dst"].startswith("documentacion/archivo/") and preview["needs_diff_confirmation"] is False
    body = {"moves": [{"src": m["src"], "dst": m["dst"]} for m in preview["moves"]], "chat_id": "c"}
    assert client.post("/docs/moves", json=body, headers=AUTH).status_code == 403
    grants.grant("c", 1)
    assert client.post("/docs/moves", json=body, headers=AUTH).status_code == 200
    (vault / "buenas-practicas/vieja.md").write_text("x")
    rules = {"moves": [{"src": "buenas-practicas/vieja.md", "dst": "buenas-practicas/nueva.md"}], "chat_id": "c"}
    assert client.post("/docs/moves", json=rules, headers=AUTH).status_code == 403
    assert client.post("/docs/moves", json={**rules, "confirmed": True}, headers=AUTH).status_code == 200


def test_a_same_named_file_of_another_type_keeps_its_link(vault):
    (vault / "documentacion/maquinas/1001 - jellyfin.canvas").write_text('{"nodes": [], "edges": []}')
    (vault / "documentacion/ref.md").write_text("[[1001 - jellyfin.canvas]] y [[1001 - jellyfin]]\n")
    mover(vault).apply([Move("documentacion/maquinas/1001 - jellyfin.md", "documentacion/maquinas/1001 - media.md")])
    assert (vault / "documentacion/ref.md").read_text() == "[[1001 - jellyfin.canvas]] y [[1001 - media]]\n"
