import pytest
from fastapi.testclient import TestClient

from app.core.config import Policy, Settings
from app.main import create_app
from app.proxmox.actions import ActionService

KEY = "e" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}

POLICY = Policy(
    node="pve",
    pool="ai-managed",
    vmid_min=1000,
    vmid_max=1003,
    protected_vmids=(1001, 100),
    lxc_templates=("local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",),
    isos=("local:iso/debian-12.iso",),
    storages=("local-lvm",),
    bridges=("vmbr1",),
    max_cores=4,
    max_memory_mb=4096,
    max_disk_gb=32,
)

LXC = {
    "hostname": "nginx-proxy",
    "template": "local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst",
    "cores": 2,
    "memory_mb": 1024,
    "disk_gb": 8,
    "storage": "local-lvm",
    "bridge": "vmbr1",
}


class FakeWriter:
    def __init__(self):
        self.members = [{"vmid": 1000, "name": "dns", "type": "lxc", "node": "pve"}]
        self.calls = []

    def pool_guests(self, pool):
        assert pool == "ai-managed"
        return self.members

    def create_lxc(self, node, params):
        self.calls.append(("create_lxc", node, params))
        return "UPID:pve:lxc"

    def create_vm(self, node, params):
        self.calls.append(("create_vm", node, params))
        return "UPID:pve:qemu"

    def power(self, node, kind, vmid, action):
        self.calls.append(("power", node, kind, vmid, action))
        return "UPID:pve:power"


@pytest.fixture
def env(tmp_path):
    writer = FakeWriter()
    app = create_app(Settings(api_key=KEY, vault_dir=tmp_path), actions=ActionService(POLICY, writer))
    return TestClient(app), writer


def test_create_lxc_uses_allowlisted_values_and_ai_pool(env):
    client, writer = env
    body = client.post("/proxmox/lxc", json=LXC, headers=AUTH).json()
    assert body["upid"] == "UPID:pve:lxc"
    _, node, params = writer.calls[0]
    assert node == "pve"
    # 1000 is used and 1001 is protected, so the first free VMID is 1002.
    assert params["vmid"] == 1002
    assert params["pool"] == "ai-managed"
    assert params["unprivileged"] == 1
    assert params["rootfs"] == "local-lvm:8"
    assert params["net0"] == "name=eth0,bridge=vmbr1,ip=dhcp"


def test_dry_run_returns_plan_without_calling_proxmox(env):
    client, writer = env
    body = client.post("/proxmox/lxc", json={**LXC, "dry_run": True}, headers=AUTH).json()
    assert body["dry_run"] is True
    assert body["plan"]["hostname"] == "nginx-proxy"
    assert writer.calls == []


@pytest.mark.parametrize(
    "override",
    [
        {"template": "local:vztmpl/evil.tar.zst"},
        {"bridge": "vmbr0"},
        {"storage": "management-disks"},
        {"cores": 16},
        {"memory_mb": 65536},
        {"disk_gb": 500},
    ],
)
def test_create_lxc_rejects_values_outside_policy(env, override):
    client, writer = env
    response = client.post("/proxmox/lxc", json={**LXC, **override}, headers=AUTH)
    assert response.status_code == 422
    assert writer.calls == []


@pytest.mark.parametrize("override", [{"hostname": "Bad_Name"}, {"ip": "not-an-ip"}, {"gateway": "nope"}])
def test_create_lxc_rejects_malformed_input(env, override):
    client, writer = env
    assert client.post("/proxmox/lxc", json={**LXC, **override}, headers=AUTH).status_code == 422
    assert writer.calls == []


def test_create_vm_attaches_allowlisted_iso(env):
    client, writer = env
    vm = {k: v for k, v in LXC.items() if k not in ("hostname", "template")}
    body = client.post("/proxmox/vm", json={**vm, "name": "k3s-1", "iso": "local:iso/debian-12.iso"}, headers=AUTH)
    assert body.status_code == 200
    params = writer.calls[0][2]
    assert params["ide2"] == "local:iso/debian-12.iso,media=cdrom"
    assert params["pool"] == "ai-managed"
    bad = client.post("/proxmox/vm", json={**vm, "name": "k3s-1", "iso": "local:iso/other.iso"}, headers=AUTH)
    assert bad.status_code == 422


def test_power_only_touches_pool_members(env):
    client, writer = env
    ok = client.post("/proxmox/guests/1000/power", json={"action": "reboot"}, headers=AUTH)
    assert ok.json()["upid"] == "UPID:pve:power"
    assert writer.calls == [("power", "pve", "lxc", 1000, "reboot")]

    outside = client.post("/proxmox/guests/105/power", json={"action": "stop"}, headers=AUTH)
    protected = client.post("/proxmox/guests/100/power", json={"action": "stop"}, headers=AUTH)
    assert outside.status_code == 403
    assert protected.status_code == 403
    assert len(writer.calls) == 1


def test_power_rejects_unknown_action(env):
    client, _ = env
    assert client.post("/proxmox/guests/1000/power", json={"action": "destroy"}, headers=AUTH).status_code == 422


def test_requires_api_key(env):
    client, writer = env
    assert client.post("/proxmox/lxc", json=LXC).status_code == 401
    assert writer.calls == []


def test_not_configured_is_503(tmp_path):
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=tmp_path)))
    assert client.get("/proxmox/policy", headers=AUTH).status_code == 503


@pytest.mark.parametrize(
    "override",
    [
        {"gateway": "192.168.20.1"},  # gateway with dhcp would be silently dropped
        {"ip": "192.168.20.15"},  # missing prefix
        {"ip": "fd00::15/64"},  # IPv6 belongs in ip6=, not ip=
    ],
)
def test_create_lxc_rejects_ambiguous_network(env, override):
    client, writer = env
    assert client.post("/proxmox/lxc", json={**LXC, **override}, headers=AUTH).status_code == 422
    assert writer.calls == []


def test_create_lxc_static_ip_with_gateway(env):
    client, writer = env
    client.post("/proxmox/lxc", json={**LXC, "ip": "192.168.20.15/24", "gateway": "192.168.20.1"}, headers=AUTH)
    assert writer.calls[0][2]["net0"] == "name=eth0,bridge=vmbr1,ip=192.168.20.15/24,gw=192.168.20.1"


def test_create_lxc_keeps_the_approved_vmid(env):
    client, writer = env
    client.post("/proxmox/lxc", json={**LXC, "vmid": 1003}, headers=AUTH)
    assert writer.calls[0][2]["vmid"] == 1003
    for vmid in (1000, 1001, 999, 2000):  # used, protected, below and above the AI range
        assert client.post("/proxmox/lxc", json={**LXC, "vmid": vmid}, headers=AUTH).status_code == 422
    assert len(writer.calls) == 1
