import pytest
from fastapi.testclient import TestClient

from app.catalog.ib_diag import decode
from app.catalog.redact import redact
from app.catalog.service import CatalogService
from app.catalog.transport import SshTransport, TransportError
from app.core.config import Settings
from app.inventory.targets import Inventory, InventoryError, parse_inventory
from app.main import create_app

WRITE_KEY = "w" * 40
READ_KEY = "r" * 40
READ = {"Authorization": f"Bearer {READ_KEY}"}
WRITE = {"Authorization": f"Bearer {WRITE_KEY}"}

INVENTORY = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {
                "hosts": {
                    "management": {"ansible_host": "10.0.0.5", "ib_kind": "vm", "ib_vmid": 105},
                    "media": {"ansible_host": "10.0.0.20", "ib_kind": "vm", "ib_vmid": 110},
                    "sneaky": {"ansible_host": "10.0.0.5", "ib_kind": "vm", "ib_vmid": 120},
                }
            },
            "lxcs": {"vars": {"ib_kind": "lxc", "ib_via": "pve"}, "hosts": {"dns": {"ib_vmid": 101}}},
            "plain": {"hosts": {"printer": {"ansible_host": "10.0.0.9"}}},
        }
    }
}


class FakeTransport:
    def __init__(self, result=(0, "ok", "")):
        self.calls = []
        self.result = result

    def run(self, address, command, user=None):
        self.calls.append((address, command))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def env(tmp_path):
    transport = FakeTransport()
    inventory = Inventory(parse_inventory(INVENTORY), protected_vmids=(105,), protected_addresses=("10.0.0.5",))
    catalog = CatalogService(lambda: inventory, transport)
    settings = Settings(api_key=WRITE_KEY, read_key=READ_KEY, vault_dir=tmp_path, data_dir=tmp_path / "runner")
    return TestClient(create_app(settings, catalog=catalog)), transport


def test_read_scope_is_separate_from_write_scope(env):
    client, transport = env
    body = {"target": "media", "operation": "memory"}
    assert client.post("/catalog/run", json=body).status_code == 401
    assert client.post("/catalog/run", json=body, headers=WRITE).status_code == 401
    assert client.post("/docs/preview", json={"note": "documentacion/a.md", "content": "x"}, headers=READ).status_code == 401
    assert client.post("/catalog/run", json=body, headers=READ).status_code == 200
    assert [address for address, _ in transport.calls] == ["10.0.0.20"]


def test_lxc_reads_go_through_the_proxmox_host(env):
    client, transport = env
    body = {"target": "dns", "operation": "logs", "args": {"unit": "pihole-FTL", "lines": 50}}
    assert client.post("/catalog/run", json=body, headers=READ).status_code == 200
    [(address, command)] = transport.calls
    assert address == "10.0.0.2"  # the Proxmox host, not the container
    # The wire format itself is pinned in test_ib_diag; here only the routing matters.
    ctid, operation, args = decode(command)
    assert (ctid, operation, args["unit"]) == (101, "logs", "pihole-FTL")


@pytest.mark.parametrize("target", ["management", "sneaky"])
def test_management_vm_is_never_a_target(env, target):
    client, transport = env
    response = client.post("/catalog/run", json={"target": target, "operation": "memory"}, headers=READ)
    assert response.status_code == 403
    assert transport.calls == []


def test_describe_hides_protected_and_untyped_hosts(env):
    client, _ = env
    body = client.get("/catalog", headers=READ).json()
    # management is protected by VMID, sneaky by sharing its address, printer has no ib_kind.
    assert {t["name"] for t in body["targets"]} == {"dns", "media", "pve"}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        pytest.param({"target": "media", "operation": "shell"}, 422, id="operation-not-in-catalog"),
        pytest.param(
            {"target": "media", "operation": "read_file", "args": {"path": "/etc/shadow"}}, 422, id="path-not-readable"
        ),
        pytest.param({"target": "media", "operation": "zpool_status"}, 422, id="host-only-operation-on-a-vm"),
        pytest.param({"target": "unknown", "operation": "memory"}, 404, id="unknown-target"),
    ],
)
def test_invalid_requests_never_reach_ssh(env, body, status):
    client, transport = env
    assert client.post("/catalog/run", json=body, headers=READ).status_code == status
    assert transport.calls == []


def test_output_is_redacted(env):
    client, transport = env
    transport.result = (0, "DB_PASSWORD=hunter2\nAuthorization: Bearer abcdefghijklmnop", "token=xyz")
    result = client.post("/catalog/run", json={"target": "media", "operation": "memory"}, headers=READ).json()
    assert "hunter2" not in result["stdout"] and "abcdefghijklmnop" not in result["stdout"]
    assert "xyz" not in result["stderr"]


def test_ssh_failures_are_502(env):
    client, transport = env
    transport.result = TransportError("SSH to 10.0.0.20 failed: Permission denied")
    assert client.post("/catalog/run", json={"target": "media", "operation": "memory"}, headers=READ).status_code == 502


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        pytest.param("postgres://app:s3cr3t@db:5432/app", "s3cr3t", id="url-credentials"),
        pytest.param("ADMIN_TOKEN=abcdef123456", "abcdef123456", id="env-assignment"),
        pytest.param('"api_key": "abcdef123456"', "abcdef123456", id="json-field"),
        pytest.param("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", "MIIE", id="pem-key"),
        pytest.param(
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "dozjgNry",
            id="jwt",
        ),
        pytest.param("Set-Cookie: session=abc123", "abc123", id="cookie"),
    ],
)
def test_redact_masks_common_secret_shapes(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"all": {"hosts": {"vm1": {"ib_kind": "vm", "ib_vmid": 1}}}}, id="vm-without-address"),
        pytest.param(
            {"all": {"hosts": {"ct": {"ib_kind": "lxc", "ib_vmid": 101, "ib_via": "nope"}}}}, id="lxc-via-unknown-host"
        ),
    ],
)
def test_inventory_rejects_targets_the_runner_cannot_reach(data):
    with pytest.raises(InventoryError):
        parse_inventory(data)


def test_ssh_transport_uses_strict_host_keys_and_no_forwarding(tmp_path):
    argv = SshTransport(tmp_path / "key", tmp_path / "known_hosts").argv("10.0.0.20", "memory")
    # "--" before the address: nothing from the request can be read as an ssh option.
    assert argv[0] == "ssh" and argv[-3:] == ["--", "10.0.0.20", "memory"]
    joined = " ".join(argv)
    for option in (
        "StrictHostKeyChecking=yes",
        "BatchMode=yes",
        "ForwardAgent=no",
        "ClearAllForwardings=yes",
        "-l diag",
        "-F /dev/null",  # never the user's ssh config; a literal argument, not a path on this OS
    ):
        assert option in joined
