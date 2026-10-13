from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, load_settings
from app.main import create_app
from app.proxmox.reader import GuestExecUnavailable, GuestNotFound

KEY = "k" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}


class FakeReader:
    def __init__(self, fail: bool = False):
        self.fail = fail

    def cluster_overview(self):
        return {"version": {"version": "8.2"}, "nodes": [{"node": "pve", "network": [], "storage": []}], "pools": []}

    def list_guests(self):
        if self.fail:
            raise RuntimeError("secret internal detail")
        return [{"vmid": 101, "name": "nginx", "type": "lxc", "node": "pve", "status": "running"}]

    def get_guest(self, vmid):
        if vmid != 101:
            raise GuestNotFound(f"Guest {vmid} not found")
        return {"vmid": 101, "current": {"status": "running"}, "config": {"cores": 2}}

    def get_task_status(self, upid):
        if not upid.startswith("UPID:"):
            raise ValueError("Invalid UPID")
        return {"status": "stopped", "exitstatus": "OK"}

    def read_guest_internals(self, vmid, command):
        return {"vmid": vmid, "command": command, "stdout": "eth0"}


def _settings(tmp_path: Path) -> Settings:
    guidelines = tmp_path / "guidelines"
    docs = tmp_path / "docs"
    guidelines.mkdir()
    docs.mkdir()
    (guidelines / "lxc.md").write_text("Use unprivileged LXC", encoding="utf-8")
    (docs / "nginx.md").write_text("nginx runs on 101", encoding="utf-8")
    return Settings(
        api_key=KEY,
        guidelines_dir=guidelines,
        docs_dir=docs,
        pve_host="",
        pve_user="",
        pve_token_name="",
        pve_token_value="",
        pve_verify_ssl=True,
    )


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(_settings(tmp_path), reader=FakeReader()))


def test_rejects_missing_and_wrong_key(client):
    assert client.get("/tools/read_docs").status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert client.get("/tools/list_guests", headers=wrong).status_code == 401


def test_read_guidelines_and_docs_keep_previous_contract(client):
    body = client.get("/tools/read_guidelines", params={"topic": "lxc"}, headers=AUTH).json()
    assert body["files_found"] == ["lxc.md"]
    assert body["documents"][0]["content"] == "Use unprivileged LXC"
    body = client.get("/tools/read_docs", headers=AUTH).json()
    assert body["files_found"] == ["nginx.md"]


def test_read_doc_note_returns_full_note_with_hash(client):
    import hashlib

    body = client.get("/tools/read_doc_note", params={"note": "nginx.md"}, headers=AUTH).json()
    assert body["content"] == "nginx runs on 101"
    assert body["sha256"] == hashlib.sha256(b"nginx runs on 101").hexdigest()


@pytest.mark.parametrize("note", ["../guidelines/lxc.md", "/etc/passwd.md", "missing.md", "nginx.txt"])
def test_read_doc_note_rejects_escapes_and_unknown(client, note):
    assert client.get("/tools/read_doc_note", params={"note": note}, headers=AUTH).status_code == 404


def test_cluster_overview(client):
    body = client.get("/tools/get_cluster_overview", headers=AUTH).json()
    assert body["nodes"][0]["node"] == "pve"


def test_missing_vault_dir_is_404(tmp_path):
    settings = _settings(tmp_path)
    (settings.docs_dir / "nginx.md").unlink()
    settings.docs_dir.rmdir()
    client = TestClient(create_app(settings, reader=FakeReader()))
    assert client.get("/tools/read_docs", headers=AUTH).status_code == 404


def test_list_and_get_guest(client):
    guests = client.get("/tools/list_guests", headers=AUTH).json()["guests"]
    assert guests[0]["vmid"] == 101
    guest = client.get("/tools/get_guest", params={"vmid": 101}, headers=AUTH)
    assert guest.status_code == 200
    assert guest.json()["config"] == {"cores": 2}
    assert client.get("/tools/get_guest", params={"vmid": 999}, headers=AUTH).status_code == 404


def test_read_guest_internals_is_documented_and_routed(client):
    response = client.get(
        "/tools/read_guest_internals",
        params={"vmid": 101, "command": "ip a"},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json()["stdout"] == "eth0"

    openapi = client.get("/openapi.json", headers=AUTH).json()
    parameter = next(
        p for p in openapi["paths"]["/tools/read_guest_internals"]["get"]["parameters"]
        if p["name"] == "command"
    )
    assert "allowlisted read-only command" in parameter["description"]


def test_lxc_guest_inspection_returns_not_implemented(tmp_path):
    class LxcReader(FakeReader):
        def read_guest_internals(self, vmid, command):
            raise GuestExecUnavailable("Native LXC exec is unavailable")

    client = TestClient(create_app(_settings(tmp_path), reader=LxcReader()))
    response = client.get(
        "/tools/read_guest_internals",
        params={"vmid": 101, "command": "ip a"},
        headers=AUTH,
    )
    assert response.status_code == 501


def test_task_status_validates_upid(client):
    ok = client.get("/tools/get_task_status", params={"upid": "UPID:pve:1:2:3:vzstart:101:root@pam:"}, headers=AUTH)
    assert ok.json()["exitstatus"] == "OK"
    assert client.get("/tools/get_task_status", params={"upid": "bad"}, headers=AUTH).status_code == 422


def test_proxmox_errors_do_not_leak_details(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(fail=True)))
    response = client.get("/tools/list_guests", headers=AUTH)
    assert response.status_code == 502
    assert "secret" not in response.text


def test_proxmox_not_configured_is_503(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=None))
    assert client.get("/tools/list_guests", headers=AUTH).status_code == 503


def test_no_write_routes_are_exposed(client):
    methods = {m for route in client.app.routes for m in getattr(route, "methods", set())}
    assert methods <= {"GET", "HEAD"}


def test_refuses_to_start_without_strong_key(monkeypatch):
    monkeypatch.setenv("TOOLS_API_KEY", "short")
    with pytest.raises(RuntimeError):
        load_settings()
