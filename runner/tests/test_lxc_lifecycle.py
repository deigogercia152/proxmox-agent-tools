"""create_lxc options checked against the policy; enroll_guest finds the address and checks the host key."""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.enroll.service import EnrollError, EnrollRequest, EnrollService
from app.main import create_app
from app.proxmox.actions import ActionService

from test_enroll import FINGERPRINT, GUESTS, MAIN, FakeTransport, service
from test_proxmox import AUTH, KEY, LXC, POLICY, FakeWriter

OPEN = replace(POLICY, bridges=("vmbr1", "vmbr2"), lxc_features=("nesting",), lxc_devices=("/dev/net/tun",))


def _create(tmp_path, policy, **extra):
    writer = FakeWriter()
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=tmp_path), actions=ActionService(policy, writer)))
    return client.post("/proxmox/lxc", json={**LXC, **extra}, headers=AUTH), writer


GUEST_NW = {
    "extra_nets": [{"bridge": "vmbr2", "ip": "192.168.50.1/24"}],
    "features": ["nesting"],
    "devices": [{"path": "/dev/net/tun"}],
    "timezone": "Europe/Madrid",
    "nameservers": ["192.168.20.1"],
    "onboot": True,
}


def test_one_call_creates_a_container_with_its_second_nic_tun_nesting_and_timezone(tmp_path):
    response, writer = _create(tmp_path, OPEN, **GUEST_NW)
    assert response.status_code == 200, response.text
    params = writer.calls[0][2]
    assert params["net1"] == "name=eth1,bridge=vmbr2,ip=192.168.50.1/24,firewall=1"
    assert params["features"] == "nesting=1" and params["dev0"] == "/dev/net/tun"
    assert params["timezone"] == "Europe/Madrid" and params["nameserver"] == "192.168.20.1" and params["onboot"] == 1
    assert "pct enter" in response.json()["notes"][0]  # no root password: say how to get in


def test_the_current_policy_refuses_every_extra(tmp_path):
    response, writer = _create(tmp_path, POLICY, **GUEST_NW)
    assert response.status_code == 422 and writer.calls == []
    detail = str(response.json())
    for needle in ("vmbr2", "nesting", "/dev/net/tun"):
        assert needle in detail


def test_mounts_are_refused_with_the_way_to_do_them(tmp_path):
    response, writer = _create(tmp_path, OPEN, mounts=["/mnt/storage/media,mp=/media"])
    assert response.status_code == 422 and "root@pam" in str(response.json()) and writer.calls == []


def test_a_plain_create_sends_exactly_the_previous_parameters(tmp_path):
    _, writer = _create(tmp_path, OPEN)
    params = writer.calls[0][2]
    assert not {"net1", "features", "dev0", "timezone", "nameserver", "onboot"} & set(params)


@pytest.mark.parametrize("bad", [{"nameservers": ["9.9.9"]}, {"timezone": "Europe/Madrid; rm"}, {"devices": [{"path": "/etc/passwd"}]}])
def test_malformed_extras_are_refused(tmp_path, bad):
    response, writer = _create(tmp_path, OPEN, **bad)
    assert response.status_code == 422 and writer.calls == []


# --- enroll --------------------------------------------------------------------------------------


def _enroll_service(tmp_path, addresses, logged):
    svc, _, _ = service(tmp_path, transport=FakeTransport())
    svc._addresses = lambda guest: addresses
    svc._creation_fingerprints = lambda guest: logged
    return svc


def test_auto_address_takes_the_first_ipv4_of_the_container(tmp_path):
    svc = _enroll_service(tmp_path, ["127.0.0.1/8", "fe80::1/64", "192.168.20.31/24", "10.9.0.1/24"], [FINGERPRINT])
    result = svc.enroll(EnrollRequest(name="guest-nw", vmid=1002, address="auto"))
    assert result["address_discovered"] == "192.168.20.31" and result["entry"]["ansible_host"] == "192.168.20.31"
    assert result["fingerprint_check"].startswith("matches") and result["plan"]["fingerprint_check"].startswith("matches")


def test_a_host_key_proxmox_did_not_create_is_refused(tmp_path):
    svc = _enroll_service(tmp_path, ["192.168.20.31/24"], ["SHA256:" + "A" * 43])
    with pytest.raises(EnrollError, match="not one Proxmox created"):
        svc.enroll(EnrollRequest(name="guest-nw", vmid=1002, address="auto", dry_run=False))
    assert not (tmp_path / "enrolled.yml").exists()


def test_without_a_creation_log_the_user_compares_by_hand(tmp_path):
    svc = _enroll_service(tmp_path, ["192.168.20.31/24"], [])
    assert "console" in svc.enroll(EnrollRequest(name="guest-nw", vmid=1002, address="auto"))["fingerprint_check"]


def test_auto_without_an_address_yet_or_only_the_management_one_is_refused(tmp_path):
    for addresses in ([], ["127.0.0.1/8"], ["10.0.0.5/24"]):
        with pytest.raises(EnrollError, match="no IPv4"):
            _enroll_service(tmp_path, addresses, []).enroll(EnrollRequest(name="guest-nw", vmid=1002, address="auto"))


def test_auto_is_refused_when_the_runner_cannot_read_addresses(tmp_path):
    svc, _, _ = service(tmp_path)
    with pytest.raises(EnrollError, match="auto"):
        svc.enroll(EnrollRequest(name="guest-nw", vmid=1002, address="auto"))
