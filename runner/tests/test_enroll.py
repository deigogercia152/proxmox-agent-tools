"""Enrollment: the runner adds a pool guest to its own inventory and known_hosts, after confirmation.
Host keys come only from authenticated Proxmox channels, never from the network."""

import base64
import hashlib
import json
import re

import pytest

from app.enroll.service import EnrollError, EnrollRequest, EnrollService
from app.inventory.targets import Inventory, InventoryError, merge_enrolled, parse_inventory

KEY_BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
PUBKEY = "ssh-ed25519 " + base64.b64encode(KEY_BLOB).decode() + " root@vault"
FINGERPRINT = "SHA256:" + base64.b64encode(hashlib.sha256(KEY_BLOB).digest()).decode().rstrip("=")

MAIN = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {"vars": {"ib_kind": "vm"}, "hosts": {"media": {"ansible_host": "10.0.0.20", "ib_vmid": 110}}},
        }
    }
}
GUESTS = [
    {"vmid": 1000, "name": "vault", "type": "qemu", "node": "pve"},
    {"vmid": 1002, "name": "proxy", "type": "lxc", "node": "pve"},
    {"vmid": 105, "name": "management", "type": "qemu", "node": "pve"},
]


class FakeTransport:
    def __init__(self, out=PUBKEY):
        self.calls, self.out = [], out

    def run(self, address, command, user=None):
        self.calls.append((address, command, user))
        return 0, self.out, ""


def service(tmp_path, guest_file=PUBKEY, transport=None, commits=None):
    commits = [] if commits is None else commits
    reads = []

    def read_guest_file(node, vmid, path):
        reads.append((node, vmid, path))
        return guest_file

    def inventory():
        enrolled = tmp_path / "enrolled.yml"
        data = merge_enrolled(MAIN, json.loads(enrolled.read_text()) if enrolled.exists() else None)
        return Inventory(parse_inventory(data), protected_vmids=(105,), protected_addresses=("10.0.0.5",))

    svc = EnrollService(
        inventory=inventory,
        main_inventory=lambda: MAIN,
        iac_dir=tmp_path,
        guests=lambda: GUESTS,
        read_guest_file=read_guest_file,
        transport=transport or FakeTransport(),
        protected_vmids=(105,),
        protected_addresses=("10.0.0.5",),
        commit=lambda paths, message: commits.append((paths, message)) or True,
    )
    return svc, reads, commits


def test_dry_run_shows_the_fingerprint_and_entry_and_writes_nothing(tmp_path):
    svc, reads, commits = service(tmp_path)
    result = svc.enroll(EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", groups=("vms",)))
    assert reads == [("pve", 1000, "/etc/ssh/ssh_host_ed25519_key.pub")]
    assert result["fingerprint"] == FINGERPRINT
    assert result["entry"] == {"ib_kind": "vm", "ib_vmid": 1000, "ansible_host": "10.0.0.21", "ib_read_user": "agent", "ib_write_user": "agent"}
    assert not (tmp_path / "enrolled.yml").exists() and not (tmp_path / "known_hosts").exists() and commits == []


def test_apply_writes_inventory_and_known_hosts_and_commits(tmp_path):
    svc, _, commits = service(tmp_path)
    result = svc.enroll(EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", groups=("vms",), dry_run=False))
    assert result["committed"] is True
    known = (tmp_path / "known_hosts").read_text()
    assert known == "10.0.0.21 " + " ".join(PUBKEY.split()[:2]) + "\n"
    inv = Inventory(parse_inventory(merge_enrolled(MAIN, json.loads((tmp_path / "enrolled.yml").read_text()))))
    vault = inv.get("vault")
    assert (vault.kind, vault.address, vault.vmid, vault.read_user) == ("vm", "10.0.0.21", 1000, "agent")
    assert "vms" in vault.groups and "enrolled" in vault.groups
    [(paths, message)] = commits
    assert paths == ["enrolled.yml", "known_hosts"] and "vault" in message


def test_re_enrolling_replaces_the_old_host_key_line(tmp_path):
    (tmp_path / "known_hosts").write_text("10.0.0.20 ssh-ed25519 OTHER\n10.0.0.21 ssh-ed25519 OLD\n")
    svc, _, _ = service(tmp_path)
    svc.enroll(EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", dry_run=False))
    lines = (tmp_path / "known_hosts").read_text().splitlines()
    assert lines[0] == "10.0.0.20 ssh-ed25519 OTHER" and len(lines) == 2 and "OLD" not in lines[1]


def test_lxc_over_ssh_reads_its_host_key_through_the_proxmox_host(tmp_path):
    transport = FakeTransport()
    svc, reads, _ = service(tmp_path, transport=transport)
    result = svc.enroll(EnrollRequest(name="proxy", vmid=1002, address="10.0.0.30"))
    assert reads == [] and transport.calls == [("10.0.0.2", "lxc 1002 host_key", None)]
    assert result["entry"] == {
        "ib_kind": "lxc", "ib_vmid": 1002, "ansible_host": "10.0.0.30", "ib_connection": "ssh", "ib_via": "pve",
        "ib_read_user": "agent", "ib_write_user": "root",
    }  # fmt: skip


def test_lxc_without_address_is_read_through_its_host_and_needs_no_key(tmp_path):
    transport = FakeTransport()
    svc, _, _ = service(tmp_path, transport=transport)
    result = svc.enroll(EnrollRequest(name="proxy", vmid=1002))
    assert transport.calls == [] and result["fingerprint"] is None
    assert result["entry"] == {"ib_kind": "lxc", "ib_vmid": 1002, "ib_via": "pve"}


@pytest.mark.parametrize(
    ("request_", "needle"),
    [
        (EnrollRequest(name="mgmt", vmid=105, address="10.0.0.9"), "105"),
        (EnrollRequest(name="other", vmid=1500, address="10.0.0.9"), "1500"),
        (EnrollRequest(name="media", vmid=1000, address="10.0.0.21"), "media"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.20"), "10.0.0.20"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.5"), "10.0.0.5"),
        (EnrollRequest(name="vault", vmid=1000), "address"),
        (EnrollRequest(name="Vault!", vmid=1000, address="10.0.0.21"), "Vault!"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.300"), "10.0.0.300"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", groups=("bad group",)), "bad group"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", read_user="root;id"), "root;id"),
        # A name or group that collides would silently widen what `hosts: <x>` targets.
        (EnrollRequest(name="localhost", vmid=1000, address="10.0.0.21"), "localhost"),
        (EnrollRequest(name="vms", vmid=1000, address="10.0.0.21"), "vms"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", groups=("media",)), "media"),
        (EnrollRequest(name="vault", vmid=1000, address="10.0.0.21", groups=("all",)), "all"),
    ],
)
def test_refuses_unsafe_or_inconsistent_requests(tmp_path, request_, needle):
    # needle: the offending value, so the refusal is the intended one.
    svc, _, _ = service(tmp_path)
    with pytest.raises(EnrollError, match=re.escape(needle)):
        svc.enroll(request_)


@pytest.mark.parametrize("content", ["", "ssh-rsa AAAA root@x", "ssh-ed25519 !!notbase64!!", "ssh-ed25519 " + base64.b64encode(b"short").decode()])
def test_refuses_anything_that_is_not_an_ed25519_public_key(tmp_path, content):
    svc, _, _ = service(tmp_path, guest_file=content)
    with pytest.raises(EnrollError):
        svc.enroll(EnrollRequest(name="vault", vmid=1000, address="10.0.0.21"))


def test_merge_enrolled_refuses_names_already_in_the_main_inventory():
    with pytest.raises(InventoryError, match="media"):
        merge_enrolled(MAIN, {"all": {"children": {"enrolled": {"hosts": {"media": {"ib_kind": "vm"}}}}}})
