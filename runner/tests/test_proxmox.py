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
    vm_templates=(9000,),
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


RUNNER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample agent-write@runner"

VM = {k: v for k, v in LXC.items() if k not in ("hostname", "template")}
VM_TEMPLATE = {**VM, "name": "vault", "template": 9000}


class FakeWriter:
    def __init__(self):
        self.members = [{"vmid": 1000, "name": "dns", "type": "lxc", "node": "pve"}]
        self.calls = []
        self.configs = {1000: {"hostname": "dns", "cores": 1, "memory": 512, "net0": "name=eth0,bridge=vmbr1,ip=dhcp"}}
        self.task_exit = "OK"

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

    def get_config(self, node, kind, vmid):
        return dict(self.configs[vmid])

    def set_config(self, node, kind, vmid, params, delete):
        self.calls.append(("set_config", node, kind, vmid, params, delete))

    def clone_vm(self, node, template, params):
        self.calls.append(("clone_vm", node, template, params))
        return "UPID:pve:clone"

    def wait_task(self, node, upid, timeout):
        self.calls.append(("wait_task", node, upid))
        if self.task_exit != "OK":
            raise RuntimeError(f"task failed: {self.task_exit}")

    def resize_disk(self, node, vmid, disk, size):
        self.calls.append(("resize_disk", node, vmid, disk, size))


def _client(tmp_path, writer, ssh_public_key=lambda: RUNNER_KEY):
    service = ActionService(POLICY, writer, ssh_public_key=ssh_public_key)
    return TestClient(create_app(Settings(api_key=KEY, vault_dir=tmp_path), actions=service))


@pytest.fixture
def env(tmp_path):
    writer = FakeWriter()
    return _client(tmp_path, writer), writer


def _add_vm(writer, vmid=1003, **config):
    writer.members.append({"vmid": vmid, "name": "media", "type": "qemu", "node": "pve"})
    writer.configs[vmid] = {
        "cores": 2,
        "memory": 2048,
        "onboot": 0,
        "ide2": "local:iso/debian-12.iso,media=cdrom",
        "net0": "virtio=BC:24:11:00:00:01,bridge=vmbr1",
        "net1": "virtio=BC:24:11:00:00:02,bridge=vmbr1",
        **config,
    }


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


def test_create_lxc_injects_the_runner_write_key_for_ssh_enrollment(env):
    client, writer = env
    client.post("/proxmox/lxc", json=LXC, headers=AUTH)
    assert writer.calls[0][2]["ssh-public-keys"] == RUNNER_KEY


def test_create_lxc_without_a_runner_key_keeps_the_previous_params(tmp_path):
    writer = FakeWriter()
    _client(tmp_path, writer, ssh_public_key=None).post("/proxmox/lxc", json=LXC, headers=AUTH)
    assert "ssh-public-keys" not in writer.calls[0][2]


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


# --- existing behaviour pinned while CreateVm and power() gained siblings --------------


def test_create_vm_iso_params_are_unchanged(env):
    client, writer = env
    client.post("/proxmox/vm", json={**VM, "name": "k3s-1", "iso": "local:iso/debian-12.iso"}, headers=AUTH)
    assert writer.calls == [
        (
            "create_vm",
            "pve",
            {
                "vmid": 1002,
                "name": "k3s-1",
                "cores": 2,
                "memory": 1024,
                "ostype": "l26",
                "scsihw": "virtio-scsi-single",
                "scsi0": "local-lvm:8",
                "ide2": "local:iso/debian-12.iso,media=cdrom",
                "net0": "virtio,bridge=vmbr1",
                "boot": "order=scsi0;ide2",
                "agent": "1",
                "pool": "ai-managed",
            },
        )
    ]


def test_power_plan_and_call_are_unchanged(env):
    client, writer = env
    dry = client.post("/proxmox/guests/1000/power", json={"action": "start", "dry_run": True}, headers=AUTH).json()
    assert dry == {
        "operation": "power",
        "dry_run": True,
        "plan": {"vmid": 1000, "name": "dns", "type": "lxc", "node": "pve", "action": "start"},
    }
    assert writer.calls == []
    client.post("/proxmox/guests/1000/power", json={"action": "start"}, headers=AUTH)
    assert writer.calls == [("power", "pve", "lxc", 1000, "start")]


# --- set_guest_options ----------------------------------------------------------------


def test_options_dry_run_shows_old_and_new_values_without_writing(env):
    client, writer = env
    _add_vm(writer)
    body = client.post(
        "/proxmox/guests/1003/options", json={"onboot": True, "memory_mb": 4096, "dry_run": True}, headers=AUTH
    ).json()
    assert body["plan"]["changes"] == {"onboot": [0, 1], "memory": [2048, 4096]}
    assert body["plan"]["delete"] == []
    assert writer.calls == []


def test_options_apply_only_the_changed_keys(env):
    client, writer = env
    _add_vm(writer)
    response = client.post("/proxmox/guests/1003/options", json={"onboot": True, "cores": 2}, headers=AUTH)
    assert response.status_code == 200
    # cores is already 2, so only onboot is sent.
    assert writer.calls == [("set_config", "pve", "qemu", 1003, {"onboot": 1}, [])]


def test_options_detach_iso_empties_the_cdrom(env):
    client, writer = env
    _add_vm(writer)
    client.post("/proxmox/guests/1003/options", json={"detach_iso": True}, headers=AUTH)
    assert writer.calls == [("set_config", "pve", "qemu", 1003, {"ide2": "none,media=cdrom"}, [])]


def test_options_detach_iso_keeps_a_cloudinit_drive(env):
    client, writer = env
    _add_vm(writer, ide2="local-lvm:vm-1003-cloudinit,media=cdrom")
    response = client.post("/proxmox/guests/1003/options", json={"detach_iso": True}, headers=AUTH)
    assert response.status_code == 422
    assert writer.calls == []


def test_options_detach_iso_is_refused_on_lxc(env):
    client, writer = env
    response = client.post("/proxmox/guests/1000/options", json={"detach_iso": True}, headers=AUTH)
    assert response.status_code == 422
    assert "only valid for VMs" in response.json()["detail"]
    assert writer.calls == []


def test_options_delete_nic(env):
    client, writer = env
    _add_vm(writer)
    body = client.post("/proxmox/guests/1003/options", json={"delete_nic": "net1"}, headers=AUTH).json()
    assert body["plan"]["delete"] == ["net1"]
    assert writer.calls == [("set_config", "pve", "qemu", 1003, {}, ["net1"])]


@pytest.mark.parametrize(
    "nic, detail",
    [("net0", "last network interface"), ("net5", "has no net5")],
)
def test_options_refuse_deleting_the_last_or_a_missing_nic(env, nic, detail):
    client, writer = env  # guest 1000 has only net0
    response = client.post("/proxmox/guests/1000/options", json={"delete_nic": nic}, headers=AUTH)
    assert response.status_code == 422
    assert detail in response.json()["detail"]
    assert writer.calls == []


def test_options_refuse_a_request_that_changes_nothing(env):
    client, writer = env
    for body in ({}, {"onboot": False}, {"cores": 1, "memory_mb": 512}):
        response = client.post("/proxmox/guests/1000/options", json=body, headers=AUTH)
        assert response.status_code == 422
        assert "Nothing to change" in response.json()["detail"]
    assert writer.calls == []


@pytest.mark.parametrize("body", [{"cores": 16}, {"memory_mb": 65536}, {"delete_nic": "eth0"}, {"cores": 0}])
def test_options_reject_values_outside_policy(env, body):
    client, writer = env
    assert client.post("/proxmox/guests/1000/options", json=body, headers=AUTH).status_code == 422
    assert writer.calls == []


def test_options_only_touch_pool_members(env):
    client, writer = env
    for vmid in (105, 100):  # outside the pool, protected
        response = client.post(f"/proxmox/guests/{vmid}/options", json={"onboot": True}, headers=AUTH)
        assert response.status_code == 403
    assert writer.calls == []


# --- create_vm from a cloud-init template ------------------------------------------------


def test_template_dry_run_shows_every_step_without_calling_proxmox(env):
    client, writer = env
    plan = client.post("/proxmox/vm", json={**VM_TEMPLATE, "dry_run": True}, headers=AUTH).json()["plan"]
    assert plan["vmid"] == 1002
    assert plan["clone"] == {"newid": 1002, "name": "vault", "pool": "ai-managed", "full": 1, "storage": "local-lvm"}
    assert plan["config"] == {
        "cores": 2,
        "memory": 1024,
        "ciuser": "agent",
        "sshkeys": "ssh-ed25519%20AAAAC3NzaC1lZDI1NTE5AAAAIExample%20agent-write%40runner",
        "ipconfig0": "ip=dhcp",
        "net0": "virtio,bridge=vmbr1",
        "onboot": 1,
        "agent": 1,
    }
    assert plan["resize"] == {"disk": "scsi0", "size": "8G"}
    assert plan["start"] is True
    assert writer.calls == []


def test_template_clone_waits_configures_resizes_and_starts(env):
    client, writer = env
    body = client.post("/proxmox/vm", json=VM_TEMPLATE, headers=AUTH).json()
    assert body["upid"] == "UPID:pve:clone"
    assert body["start_upid"] == "UPID:pve:power"
    assert [c[0] for c in writer.calls] == ["clone_vm", "wait_task", "set_config", "resize_disk", "power"]
    assert writer.calls[0][:3] == ("clone_vm", "pve", 9000)
    assert writer.calls[1] == ("wait_task", "pve", "UPID:pve:clone")
    assert writer.calls[2][1:4] == ("pve", "qemu", 1002)
    assert writer.calls[3] == ("resize_disk", "pve", 1002, "scsi0", "8G")
    assert writer.calls[4] == ("power", "pve", "qemu", 1002, "start")


def test_template_static_ip_and_no_start(env):
    client, writer = env
    body = {**VM_TEMPLATE, "ip": "192.168.20.30/24", "gateway": "192.168.20.1", "start": False}
    client.post("/proxmox/vm", json=body, headers=AUTH)
    assert writer.calls[2][4]["ipconfig0"] == "ip=192.168.20.30/24,gw=192.168.20.1"
    assert "power" not in [c[0] for c in writer.calls]


def test_failed_clone_task_stops_before_configuring(env):
    client, writer = env
    writer.task_exit = "clone failed: no space"
    assert client.post("/proxmox/vm", json=VM_TEMPLATE, headers=AUTH).status_code == 502
    assert [c[0] for c in writer.calls] == ["clone_vm", "wait_task"]


@pytest.mark.parametrize(
    "override",
    [
        {"template": 9001},  # not allowlisted
        {"iso": "local:iso/debian-12.iso"},  # both sources
        {"template": None},  # no source
        {"gateway": "192.168.20.1"},  # gateway with dhcp
        {"ip": "192.168.20.30"},  # missing prefix
        {"bridge": "vmbr0"},
        {"cores": 16},
    ],
)
def test_template_rejects_invalid_requests(env, override):
    client, writer = env
    assert client.post("/proxmox/vm", json={**VM_TEMPLATE, **override}, headers=AUTH).status_code == 422
    assert writer.calls == []


@pytest.mark.parametrize("extra", [{"ip": "192.168.20.30/24"}, {"start": False}])
def test_iso_path_refuses_template_only_fields(env, extra):
    client, writer = env
    body = {**VM, "name": "win", "iso": "local:iso/debian-12.iso", **extra}
    assert client.post("/proxmox/vm", json=body, headers=AUTH).status_code == 422
    assert writer.calls == []


def test_template_needs_the_runner_write_key(tmp_path):
    writer = FakeWriter()
    client = _client(tmp_path, writer, ssh_public_key=None)
    response = client.post("/proxmox/vm", json={**VM_TEMPLATE, "dry_run": True}, headers=AUTH)
    assert response.status_code == 422
    assert "write key" in response.json()["detail"]
    assert writer.calls == []


def test_policy_lists_vm_templates(env):
    client, _ = env
    assert client.get("/proxmox/policy", headers=AUTH).json()["vm_templates"] == [9000]
