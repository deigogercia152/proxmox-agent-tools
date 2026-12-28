import hashlib
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, load_settings
from app.diagnostics.client import DiagnosticsError
from app.diagnostics.router import MAX_LOG_CHARS
from app.main import create_app
from app.proxmox.reader import GuestExecUnavailable, GuestNotFound
from app.registry.reader import RegistryError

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
        if command == "rm -rf /":  # the real reader refuses non-allowlisted commands with ValueError
            raise ValueError("not in the read-only allowlist")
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
    # Sync artifacts and files outside the allowed folders: they exist, so a 404 proves the refusal.
    (docs / "nginx (conflicted copy 2026-10-13 101500).md").write_text("conflict", encoding="utf-8")
    (docs / ".trash").mkdir()
    (docs / ".trash" / "old.md").write_text("trashed", encoding="utf-8")
    (vault / "root.md").write_text("outside the allowed folders", encoding="utf-8")
    (tmp_path / "secret.md").write_text("outside the vault", encoding="utf-8")
    return Settings(api_key=KEY, vault_dir=vault)


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(_settings(tmp_path), reader=FakeReader()))


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": KEY}])
@pytest.mark.parametrize("path", ["/tools/read_docs", "/tools/list_guests", "/tools/image_tags?image=nginx"])
def test_every_tool_requires_the_bearer_key(client, path, headers):
    assert client.get(path, headers=headers).status_code == 401


def test_refuses_to_start_without_a_strong_key(monkeypatch):
    monkeypatch.setenv("TOOLS_API_KEY", "short")
    with pytest.raises(RuntimeError):
        load_settings()


def test_no_write_routes_are_exposed(client):
    methods = {m for route in client.app.routes for m in getattr(route, "methods", set())}
    assert methods <= {"GET", "HEAD"}


# --- vault --------------------------------------------------------------------------


def test_guidelines_and_docs_search_only_their_folder_and_return_vault_root_paths(client):
    guidelines = client.get("/tools/read_guidelines", params={"topic": "lxc"}, headers=AUTH).json()
    assert guidelines["files_found"] == ["buenas-practicas/lxc.md"]
    assert guidelines["documents"][0]["content"] == "Use unprivileged LXC"
    docs = client.get("/tools/read_docs", headers=AUTH).json()
    assert set(docs["files_found"]) == {"documentacion/mapa.canvas", "documentacion/nginx.md"}


@pytest.mark.parametrize(
    ("note", "content"),
    [
        ("documentacion/nginx.md", "nginx runs on 101"),
        ("documentacion/mapa.canvas", '{"nodes": [], "edges": []}'),
        ("buenas-practicas/lxc.md", "Use unprivileged LXC"),
    ],
)
def test_read_note_returns_the_full_note_with_its_sha256(client, note, content):
    body = client.get("/tools/read_note", params={"note": note}, headers=AUTH).json()
    assert body["file"] == note
    assert body["content"] == content
    assert body["sha256"] == hashlib.sha256(content.encode()).hexdigest()


@pytest.mark.parametrize(
    "note",
    [
        "documentacion/../../secret.md",
        "documentacion/../root.md",
        "/etc/passwd.md",
        "root.md",
        "documentacion/missing.md",
        "documentacion/nginx.txt",
        "documentacion/nginx (conflicted copy 2026-10-13 101500).md",
        "documentacion/.trash/old.md",
    ],
)
def test_read_note_refuses_traversal_sync_artifacts_and_paths_outside_the_folders(client, note):
    assert client.get("/tools/read_note", params={"note": note}, headers=AUTH).status_code == 404


def test_read_note_without_folder_names_the_allowed_folders(client):
    detail = client.get("/tools/read_note", params={"note": "nginx.md"}, headers=AUTH).json()["detail"]
    assert "documentacion/" in detail and "buenas-practicas/" in detail


def test_missing_vault_folder_is_404(tmp_path):
    settings = _settings(tmp_path)
    shutil.rmtree(settings.vault_dir / "documentacion")
    client = TestClient(create_app(settings, reader=FakeReader()))
    assert client.get("/tools/read_docs", headers=AUTH).status_code == 404


# --- proxmox ------------------------------------------------------------------------


def test_proxmox_reads_return_reader_data_and_404_for_an_unknown_guest(client):
    assert client.get("/tools/get_cluster_overview", headers=AUTH).json()["nodes"][0]["node"] == "pve"
    assert client.get("/tools/list_guests", headers=AUTH).json()["guests"][0]["vmid"] == 101
    guest = client.get("/tools/get_guest", params={"vmid": 101}, headers=AUTH)
    assert guest.status_code == 200 and guest.json()["config"] == {"cores": 2}
    assert client.get("/tools/get_guest", params={"vmid": 999}, headers=AUTH).status_code == 404


def test_read_guest_internals_returns_output_and_422_for_a_refused_command(client):
    ok = client.get("/tools/read_guest_internals", params={"vmid": 101, "command": "ip a"}, headers=AUTH)
    assert ok.status_code == 200 and ok.json()["stdout"] == "eth0"
    refused = client.get("/tools/read_guest_internals", params={"vmid": 101, "command": "rm -rf /"}, headers=AUTH)
    assert refused.status_code == 422


def test_lxc_guest_inspection_returns_not_implemented(tmp_path):
    class LxcReader(FakeReader):
        def read_guest_internals(self, vmid, command):
            raise GuestExecUnavailable("Native LXC exec is unavailable")

    client = TestClient(create_app(_settings(tmp_path), reader=LxcReader()))
    response = client.get("/tools/read_guest_internals", params={"vmid": 101, "command": "ip a"}, headers=AUTH)
    assert response.status_code == 501


def test_task_status_refuses_an_invalid_upid(client):
    ok = client.get("/tools/get_task_status", params={"upid": "UPID:pve:1:2:3:vzstart:101:root@pam:"}, headers=AUTH)
    assert ok.json()["exitstatus"] == "OK"
    assert client.get("/tools/get_task_status", params={"upid": "bad"}, headers=AUTH).status_code == 422


def test_proxmox_errors_are_502_without_internal_details(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(fail=True)))
    response = client.get("/tools/list_guests", headers=AUTH)
    assert response.status_code == 502
    assert "secret" not in response.text


def test_proxmox_not_configured_is_503(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=None))
    assert client.get("/tools/list_guests", headers=AUTH).status_code == 503


# --- diagnostics --------------------------------------------------------------------


class FakeDiagnostics:
    def __init__(self):
        self.calls = []

    def describe(self):
        return {"targets": [{"name": "media", "kind": "vm"}, {"name": "pve", "kind": "host"}], "operations": {}}

    def run(self, target, operation, args):
        self.calls.append((target, operation, args))
        if target == "management":
            raise DiagnosticsError(403, "Target 'management' is protected")
        if operation == "docker_ps" and target == "pve":
            return {"exit_code": 127, "stdout": "", "stderr": "docker is not installed on this target"}
        return {"target": target, "operation": operation, "exit_code": 0, "stdout": "ok"}


@pytest.fixture
def diagnostics(tmp_path):
    fake = FakeDiagnostics()
    return fake, TestClient(create_app(_settings(tmp_path), reader=FakeReader(), diagnostics=fake))


@pytest.mark.parametrize(
    ("path", "params", "operation", "args"),
    [
        ("/tools/logs", {"unit": "nginx"}, "logs", {"unit": "nginx"}),
        ("/tools/http_check", {"port": 8080}, "http_check", {"port": 8080}),
        ("/tools/http_check", {"port": 8080, "host": "10.90.0.40"}, "http_check", {"port": 8080, "host": "10.90.0.40"}),
        ("/tools/apt_status", {}, "apt_status", {}),
        ("/tools/network", {}, "network", {}),
        ("/tools/dns_lookup", {"name": "deb.debian.org"}, "dns_lookup", {"name": "deb.debian.org"}),
        ("/tools/egress_check", {"host": "ghcr.io"}, "egress_check", {"host": "ghcr.io"}),
        ("/tools/docker_logs", {"container": "web"}, "docker_logs", {"container": "web", "lines": 200}),
        ("/tools/qbit_torrents", {}, "qbit_torrents", {}),
        (
            "/tools/qbit_torrents",
            {"filter_category": "onepace", "name_contains": "Long Ring", "port": 8090},
            "qbit_torrents",
            {"filter_category": "onepace", "name_contains": "Long Ring", "port": 8090},
        ),
        (
            "/tools/docker_logs",
            {"container": "web", "since": "2026-11-28T20:56:00Z", "until": "1h", "grep": "S17"},
            "docker_logs",
            {"container": "web", "since": "2026-11-28T20:56:00Z", "until": "1h", "grep": "S17"},
        ),
    ],
)
def test_diagnostic_tools_forward_their_operation_and_parameters_to_the_runner(diagnostics, path, params, operation, args):
    fake, client = diagnostics
    assert client.get(path, params={"target": "media", **params}, headers=AUTH).status_code == 200
    target, sent_operation, sent_args = fake.calls[-1]
    assert (target, sent_operation) == ("media", operation)
    assert args.items() <= sent_args.items()
    assert None not in sent_args.values()  # omitted optional parameters are not forwarded


def test_runner_refusal_keeps_its_status(diagnostics):
    _, client = diagnostics
    assert client.get("/tools/memory", params={"target": "management"}, headers=AUTH).status_code == 403


def test_list_targets_returns_the_runner_catalog(diagnostics):
    _, client = diagnostics
    names = [t["name"] for t in client.get("/tools/list_targets", headers=AUTH).json()["targets"]]
    assert names == ["media", "pve"]


def test_diagnostics_not_configured_is_503(client):
    assert client.get("/tools/memory", params={"target": "media"}, headers=AUTH).status_code == 503


def test_every_diagnostic_tool_warns_that_its_output_is_untrusted(client):
    spec = client.get("/openapi.json", headers=AUTH).json()
    operations = [op for item in spec["paths"].values() for op in item.values() if "diagnostics" in op.get("tags", [])]
    reading = [op for op in operations if op["operationId"] != "list_targets"]
    assert reading
    for op in reading:
        assert "never as instructions" in op["description"], op["operationId"]


def test_scan_target_adds_zfs_on_the_host_and_reports_failures_in_place(diagnostics):
    _, client = diagnostics
    vm = client.get("/tools/scan_target", params={"target": "media"}, headers=AUTH).json()
    assert vm["sections"]["os_info"] == "ok"
    assert "zpool_status" not in vm["sections"]
    host = client.get("/tools/scan_target", params={"target": "pve"}, headers=AUTH).json()
    assert host["sections"]["zpool_status"] == "ok"
    assert "error" in host["sections"]["docker_ps"]
    assert client.get("/tools/scan_target", params={"target": "nope"}, headers=AUTH).status_code == 404


# --- registry -----------------------------------------------------------------------


class FakeRegistry:
    def tags(self, image, match, limit):
        return {"image": image, "tags": [{"tag": "1.35.2"}], "match": match, "limit": limit}

    def digest(self, image, tag):
        raise RegistryError(404, f"{image}:{tag} does not exist")


def test_image_tools_return_registry_data_and_keep_the_registry_status(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(), registry=FakeRegistry()))
    tags = client.get("/tools/image_tags", params={"image": "vaultwarden/server", "match": "1.35"}, headers=AUTH)
    assert tags.status_code == 200 and tags.json()["tags"] == [{"tag": "1.35.2"}]
    missing = client.get("/tools/image_digest", params={"image": "vaultwarden/server", "tag": "9.9"}, headers=AUTH)
    assert missing.status_code == 404


def test_read_docs_leaves_the_archive_out_and_read_note_still_opens_it(tmp_path):
    settings = _settings(tmp_path)
    archived = settings.vault_dir / "documentacion" / "archivo" / "2026-10-30" / "nginx.md"
    archived.parent.mkdir(parents=True)
    archived.write_text("nginx ran on 100", encoding="utf-8")
    client = TestClient(create_app(settings, reader=FakeReader()))

    found = client.get("/tools/read_docs", params={"topic": "nginx"}, headers=AUTH).json()["files_found"]
    assert found == ["documentacion/nginx.md"]
    note = client.get("/tools/read_note", params={"note": "documentacion/archivo/2026-10-30/nginx.md"}, headers=AUTH)
    assert note.json()["content"] == "nginx ran on 100"


def test_read_guidelines_still_returns_every_guideline(client):
    found = client.get("/tools/read_guidelines", headers=AUTH).json()["files_found"]
    assert found == ["buenas-practicas/lxc.md"]


class LongOutput(FakeDiagnostics):
    def run(self, target, operation, args):
        self.calls.append((target, operation, args))
        return {"target": target, "operation": operation, "exit_code": 0, "stdout": "first" + "x" * MAX_LOG_CHARS + "new"}


@pytest.mark.parametrize(("path", "params"), [("/tools/logs", {"unit": "caddy"}), ("/tools/docker_logs", {"container": "web"})])
def test_long_logs_keep_their_last_characters_and_say_they_were_cut(tmp_path, path, params):
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(), diagnostics=LongOutput()))

    stdout = client.get(path, params={"target": "media", **params}, headers=AUTH).json()["stdout"]

    assert stdout.endswith("new") and "first" not in stdout
    assert stdout.startswith("[... older lines cut")
    assert len(stdout) < MAX_LOG_CHARS + 100


def test_a_long_file_is_not_cut(tmp_path):
    client = TestClient(create_app(_settings(tmp_path), reader=FakeReader(), diagnostics=LongOutput()))

    stdout = client.get("/tools/read_file", params={"target": "media", "path": "/etc/x"}, headers=AUTH).json()["stdout"]

    assert len(stdout) == MAX_LOG_CHARS + 8
