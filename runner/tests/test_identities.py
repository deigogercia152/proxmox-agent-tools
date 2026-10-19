"""Per-target SSH users: targets can move to the single `agent` user one at a time."""

import json

import pytest

from app.catalog.service import CatalogService
from app.catalog.transport import SshTransport
from app.inventory.targets import Inventory, InventoryError, parse_inventory
from app.plans.bundle import render_inventory

INVENTORY = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {
                "vars": {"ib_kind": "vm"},
                "hosts": {
                    "media": {"ansible_host": "10.0.0.20", "ib_vmid": 110},
                    "vault": {"ansible_host": "10.0.0.21", "ib_vmid": 1000, "ib_read_user": "agent", "ib_write_user": "agent"},
                },
            },
            "lxcs": {"vars": {"ib_kind": "lxc", "ib_via": "pve"}, "hosts": {"dns": {"ib_vmid": 101}}},
        }
    }
}


class FakeTransport:
    def __init__(self):
        self.calls = []

    def run(self, address, command, user=None):
        self.calls.append((address, command, user))
        return 0, "ok", ""


def inventory():
    return Inventory(parse_inventory(INVENTORY))


def test_targets_carry_their_ssh_users_only_when_the_inventory_sets_them():
    inv = inventory()
    assert (inv.get("vault").read_user, inv.get("vault").write_user) == ("agent", "agent")
    assert (inv.get("media").read_user, inv.get("media").write_user) == (None, None)


@pytest.mark.parametrize("user", ["root;id", "-oProxyCommand=x", "Agent", "a b", ""])
def test_ssh_users_must_be_plain_unix_names(user):
    data = json.loads(json.dumps(INVENTORY))
    data["all"]["children"]["vms"]["hosts"]["media"]["ib_read_user"] = user
    with pytest.raises(InventoryError):
        parse_inventory(data)


def test_reads_use_the_target_user_and_lxcs_use_their_host_user():
    transport = FakeTransport()
    catalog = CatalogService(inventory, transport)
    catalog.run("vault", "memory", {})
    catalog.run("media", "memory", {})
    catalog.run("dns", "memory", {})
    assert [(a, u) for a, _, u in transport.calls] == [("10.0.0.21", "agent"), ("10.0.0.20", None), ("10.0.0.2", None)]


def login_user(argv):
    return argv[argv.index("-l") + 1]


def test_ssh_transport_logs_in_as_the_given_user_or_its_default(tmp_path):
    transport = SshTransport(tmp_path / "key", tmp_path / "known_hosts", user="diag")
    assert login_user(transport.argv("10.0.0.21", "memory", "agent")) == "agent"
    assert login_user(transport.argv("10.0.0.20", "memory")) == "diag"


def test_ssh_transport_ends_options_before_the_address_and_command(tmp_path):
    argv = SshTransport(tmp_path / "key", tmp_path / "known_hosts").argv("10.0.0.21", "memory")
    assert argv[-3:] == ["--", "10.0.0.21", "memory"]


def test_plan_inventory_uses_the_target_write_user_or_the_default(tmp_path):
    inv = inventory()
    hosts = json.loads(render_inventory([inv.get("vault"), inv.get("media")], inv, tmp_path, write_user="ansible"))["all"]["hosts"]
    assert hosts["vault"]["ansible_user"] == "agent"
    assert hosts["media"]["ansible_user"] == "ansible"


SSH_LXC = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "lxcs": {
                "vars": {"ib_kind": "lxc", "ib_via": "pve", "ansible_host": "10.0.0.2"},
                "hosts": {
                    "dns": {"ib_vmid": 101},
                    "proxy": {"ib_vmid": 1002, "ib_connection": "ssh", "ansible_host": "10.0.0.30", "ib_write_user": "root"},
                },
            },
        }
    }
}


def test_lxcs_are_reached_through_the_host_unless_they_use_ssh():
    inv = Inventory(parse_inventory(SSH_LXC))
    dns, proxy = inv.get("dns"), inv.get("proxy")
    assert (dns.connection, dns.address, inv.address_of(dns), inv.ssh_target(dns).name) == ("pct", None, "10.0.0.2", "pve")
    assert (proxy.connection, proxy.address, inv.address_of(proxy), inv.ssh_target(proxy).name) == ("ssh", "10.0.0.30", "10.0.0.30", "proxy")


def test_ssh_lxc_reads_run_on_the_container_without_pct_exec():
    transport = FakeTransport()
    catalog = CatalogService(lambda: Inventory(parse_inventory(SSH_LXC)), transport)
    catalog.run("proxy", "memory", {})
    catalog.run("dns", "memory", {})
    assert [(a, c) for a, c, _ in transport.calls] == [("10.0.0.30", "memory"), ("10.0.0.2", "lxc 101 memory")]


@pytest.mark.parametrize("vars_", [{"ib_connection": "ssh"}, {"ib_connection": "telnet", "ansible_host": "10.0.0.31"}])
def test_ssh_lxcs_need_an_address_and_a_known_connection(vars_):
    data = json.loads(json.dumps(SSH_LXC))
    data["all"]["children"]["lxcs"]["vars"].pop("ansible_host")
    data["all"]["children"]["lxcs"]["hosts"]["proxy"] = {"ib_vmid": 1002, **vars_}
    with pytest.raises(InventoryError):
        parse_inventory(data)


def test_ssh_trusts_the_bootstrap_and_the_enrolled_known_hosts(tmp_path):
    transport = SshTransport(tmp_path / "key", tmp_path / "known_hosts", extra_known_hosts=(tmp_path / "iac_known",))
    argv = transport.argv("10.0.0.21", "memory")
    assert f"UserKnownHostsFile={tmp_path / 'known_hosts'} {tmp_path / 'iac_known'}" in argv
    assert f"UserKnownHostsFile={tmp_path / 'known_hosts'}" in SshTransport(tmp_path / "key", tmp_path / "known_hosts").argv("a", "b")


def test_plans_reach_ssh_lxcs_directly_and_pct_lxcs_through_the_host(tmp_path):
    inv = Inventory(parse_inventory(SSH_LXC))
    hosts = json.loads(render_inventory([inv.get("proxy"), inv.get("dns")], inv, tmp_path, write_user="ansible"))["all"]["hosts"]
    assert hosts["proxy"]["ansible_host"] == "10.0.0.30" and hosts["proxy"]["ansible_user"] == "root"
    assert "ansible_connection" not in hosts["proxy"]
    assert hosts["dns"]["ansible_connection"] == "community.proxmox.proxmox_pct_remote"


def test_plans_trust_the_enrolled_known_hosts_too(tmp_path):
    inv = inventory()
    extra = (tmp_path / "iac" / "known_hosts",)
    hosts = json.loads(render_inventory([inv.get("vault")], inv, tmp_path, write_user="ansible", known_hosts=extra))
    args = hosts["all"]["hosts"]["vault"]["ansible_ssh_common_args"]
    assert f"UserKnownHostsFile='{tmp_path / 'known_hosts'} {extra[0]}'" in args
