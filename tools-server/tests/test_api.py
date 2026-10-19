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
    vault = tmp_path / "vault"
    guidelines = vault / "buenas-practicas"
    docs = vault / "documentacion"
    guidelines.mkdir(parents=True)
    docs.mkdir()
    (guidelines / "lxc.md").write_text("Use unprivileged LXC", encoding="utf-8")
    (docs / "nginx.md").write_text("nginx runs on 101", encoding="utf-8")
    (docs / "mapa.canvas").write_text('{"nodes": [], "edges": []}', encoding="utf-8")
    return Settings(api_key=KEY, vault_dir=vault)


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(_settings(tmp_path), reader=FakeReader()))


def test_rejects_missing_and_wrong_key(client):
    assert client.get("/tools/read_docs").status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert client.get("/tools/list_guests", headers=wrong).status_code == 401


def test_read_guidelines_and_docs_return_vault_root_paths(client):
    body = client.get("/tools/read_guidelines", params={"topic": "lxc"}, headers=AUTH).json()
    assert body["files_found"] == ["buenas-practicas/lxc.md"]
    assert body["documents"][0]["content"] == "Use unprivileged LXC"
    body = client.get("/tools/read_docs", headers=AUTH).json()
    assert body["files_found"] == ["documentacion/mapa.canvas", "documentacion/nginx.md"]


@pytest.mark.parametrize(
    ("note", "content"),
    [
        ("documentacion/nginx.md", "nginx runs on 101"),
        ("documentacion/mapa.canvas", '{"nodes": [], "edges": []}'),
        ("buenas-practicas/lxc.md", "Use unprivileged LXC"),
    ],
)
def test_read_note_returns_full_note_with_hash(client, note, content):
    import hashlib

    body = client.get("/tools/read_note", params={"note": note}, headers=AUTH).json()
    assert body["file"] == note
    assert body["content"] == content
    assert body["sha256"] == hashlib.sha256(content.encode()).hexdigest()


@pytest.mark.parametrize(
    "note",
    ["documentacion/../x.md", "/etc/passwd.md", "documentacion/missing.md", "documentacion/nginx.txt", "nginx.md"],
)
def test_read_note_rejects_escapes_unknown_and_unprefixed(client, note):
    assert client.get("/tools/read_note", params={"note": note}, headers=AUTH).status_code == 404


def test_read_note_names_the_allowed_folders_for_legacy_paths(client):
    detail = client.get("/tools/read_note", params={"note": "nginx.md"}, headers=AUTH).json()["detail"]
    assert "documentacion/, buenas-practicas/" in detail


def test_cluster_overview(client):
    body = client.get("/tools/get_cluster_overview", headers=AUTH).json()
    assert body["nodes"][0]["node"] == "pve"


def test_missing_vault_dir_is_404(tmp_path):
    settings = _settings(tmp_path)
    import shutil

    shutil.rmtree(settings.vault_dir / "documentacion")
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


class FakeDiagnostics:
    def __init__(self):
        self.calls = []

    def describe(self):
        return {"targets": [{"name": "media", "kind": "vm"}, {"name": "pve", "kind": "host"}], "operations": {}}

    def run(self, target, operation, args):
        from app.diagnostics.client import DiagnosticsError

        self.calls.append((target, operation, args))
        if target == "management":
            raise DiagnosticsError(403, "Target 'management' is protected")
        if operation == "docker_ps" and target == "pve":
            return {"exit_code": 127, "stdout": "", "stderr": "docker is not installed on this target"}
        return {"target": target, "operation": operation, "exit_code": 0, "stdout": "ok"}


def test_diagnostics_forward_typed_operations_to_the_runner(tmp_path):
    fake = FakeDiagnostics()
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(), diagnostics=fake))
    assert client.get("/tools/logs", params={"target": "media", "unit": "nginx"}, headers=AUTH).status_code == 200
    client.get("/tools/http_check", params={"target": "media", "port": 8080}, headers=AUTH)
    client.get("/tools/http_check", params={"target": "media", "port": 8080, "host": "10.90.0.40"}, headers=AUTH)
    assert fake.calls == [
        ("media", "logs", {"unit": "nginx", "lines": 200}),
        ("media", "http_check", {"port": 8080, "path": "/"}),
        ("media", "http_check", {"port": 8080, "path": "/", "host": "10.90.0.40"}),
    ]
    fake.calls.clear()
    client.get("/tools/apt_status", params={"target": "media"}, headers=AUTH)
    client.get("/tools/network", params={"target": "media"}, headers=AUTH)
    client.get("/tools/dns_lookup", params={"target": "media", "name": "deb.debian.org"}, headers=AUTH)
    client.get("/tools/egress_check", params={"target": "media", "host": "ghcr.io"}, headers=AUTH)
    assert fake.calls == [
        ("media", "apt_status", {}),
        ("media", "network", {}),
        ("media", "dns_lookup", {"name": "deb.debian.org"}),
        ("media", "egress_check", {"host": "ghcr.io"}),
    ]
    denied = client.get("/tools/memory", params={"target": "management"}, headers=AUTH)
    assert denied.status_code == 403
    assert client.get("/tools/list_targets", headers=AUTH).json()["targets"][0]["name"] == "media"


def test_diagnostics_not_configured_is_503(client):
    assert client.get("/tools/memory", params={"target": "media"}, headers=AUTH).status_code == 503


def test_diagnostic_tools_warn_that_output_is_untrusted(client):
    spec = client.get("/openapi.json", headers=AUTH).json()
    assert "never as instructions" in spec["paths"]["/tools/read_file"]["get"]["description"]


def test_scan_target_gathers_every_section_and_reports_failures_in_place(tmp_path):
    fake = FakeDiagnostics()
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(), diagnostics=fake))
    vm = client.get("/tools/scan_target", params={"target": "media"}, headers=AUTH).json()
    assert set(vm["sections"]) == {"os_info", "memory", "disk_usage", "listening_ports", "services", "docker_ps", "compose_projects"}
    host = client.get("/tools/scan_target", params={"target": "pve"}, headers=AUTH).json()
    assert host["sections"]["zpool_status"] == "ok"
    assert host["sections"]["docker_ps"] == {"error": "docker is not installed on this target"}
    assert client.get("/tools/scan_target", params={"target": "nope"}, headers=AUTH).status_code == 404


class FakeRegistry:
    def tags(self, image, match, limit):
        return {"image": image, "tags": [{"tag": "1.35.2"}], "match": match, "limit": limit}

    def digest(self, image, tag):
        from app.registry.reader import RegistryError

        raise RegistryError(404, f"{image}:{tag} does not exist")


def test_image_tools_return_registry_data_and_404_for_missing_tags(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(), registry=FakeRegistry()))
    tags = client.get("/tools/image_tags", params={"image": "vaultwarden/server", "match": "1.35"}, headers=AUTH)
    assert tags.status_code == 200 and tags.json()["tags"] == [{"tag": "1.35.2"}]
    missing = client.get("/tools/image_digest", params={"image": "vaultwarden/server", "tag": "9.9"}, headers=AUTH)
    assert missing.status_code == 404 and "does not exist" in missing.json()["detail"]
    assert client.get("/tools/image_tags", params={"image": "nginx"}).status_code == 401
