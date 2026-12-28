"""GET /status and POST /vault/sync."""

import json

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app

KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}


def _vault(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    (vault / "buenas-practicas").mkdir()
    return vault


def test_status_reports_version_plans_history_and_conflicts(tmp_path):
    vault = _vault(tmp_path)
    (vault / "documentacion" / "pendientes (conflicted copy 2026-10-27 101500).md").write_text("x")
    status_file = tmp_path / "sync" / "status.json"
    status_file.parent.mkdir()
    status_file.write_text(json.dumps({"finished_at": "2026-10-27T10:15:00Z", "ok": False, "folders": []}))
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=vault, vault_sync_status=status_file)))
    client.post("/docs/grants", json={"chat_id": "c", "hours": 1}, headers=AUTH)
    client.post("/docs/notes", json={"note": "documentacion/a.md", "content": "a", "chat_id": "c"}, headers=AUTH)
    status = client.get("/status", headers=AUTH).json()
    assert status["version"] and status["active_plans"] == [] and status["locked_targets"] == []
    assert status["vault_history"][0]["message"] == "docs: create documentacion/a.md"
    assert status["vault_sync"]["conflicts"] == ["documentacion/pendientes (conflicted copy 2026-10-27 101500).md"]
    assert status["vault_sync"]["last_run"]["ok"] is False


def test_status_needs_the_write_key(tmp_path):
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=_vault(tmp_path))))
    assert client.get("/status").status_code in (401, 403)


def test_sync_now_touches_the_trigger_or_says_it_is_not_set_up(tmp_path):
    vault = _vault(tmp_path)
    assert TestClient(create_app(Settings(api_key=KEY, vault_dir=vault))).post("/vault/sync", headers=AUTH).status_code == 503
    trigger = tmp_path / "sync" / "request"
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=vault, vault_sync_trigger=trigger)))
    assert client.post("/vault/sync", headers=AUTH).json()["requested"] is True
    assert trigger.is_file()
    assert client.get("/status", headers=AUTH).json()["vault_sync"]["sync_requested_at"]
