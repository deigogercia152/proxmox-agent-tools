"""get_task_log and the interfaces in get_guest."""

from unittest.mock import Mock

import pytest

from app.proxmox.reader import ProxmoxApiReader

UPID = "UPID:karlingas-core:0003A2F1:01B2C3D4:6720F0A1:vzcreate:1001:root@pam!infra-brain:"


def _reader(kind="lxc", status="running"):
    reader = object.__new__(ProxmoxApiReader)
    reader._api = Mock()
    reader._api.cluster.resources.get.return_value = [{"vmid": 1001, "type": kind, "node": "pve"}]
    endpoint = getattr(reader._api.nodes.return_value, kind).return_value
    endpoint.status.current.get.return_value = {"status": status}
    endpoint.config.get.return_value = {"hostname": "guest-nw"}
    return reader, endpoint


def test_task_log_returns_redacted_lines_of_that_task():
    reader, _ = _reader()
    reader._api.nodes.return_value.tasks.return_value.log.get.return_value = [
        {"n": 1, "t": "Creating SSH host key 'ssh_host_ed25519_key' - this may take some time ..."},
        {"n": 2, "t": "SHA256:abcDEF123 root@guest-nw"},
        {"n": 3, "t": "password=hunter2"},
    ]
    result = reader.get_task_log(UPID, 500)
    reader._api.nodes.assert_called_with("karlingas-core")
    reader._api.nodes.return_value.tasks.assert_called_with(UPID)
    assert result["lines"][1] == "SHA256:abcDEF123 root@guest-nw"
    assert "hunter2" not in result["lines"][2]


@pytest.mark.parametrize("upid", ["UPID:pve:1", "../../nodes", "UPID:pve:0003A2F1:01B2C3D4:6720F0A1:vzcreate:1001:root@pam:/../x", ""])
def test_task_log_refuses_anything_but_a_upid(upid):
    reader, _ = _reader()
    with pytest.raises(ValueError):
        reader.get_task_log(upid, 10)
    reader._api.nodes.return_value.tasks.assert_not_called()


def test_a_running_lxc_shows_its_addresses():
    reader, endpoint = _reader("lxc")
    endpoint.interfaces.get.return_value = [
        {"name": "lo", "hwaddr": "00:00:00:00:00:00", "inet": "127.0.0.1/8"},
        {"name": "eth0", "hwaddr": "bc:24:11:aa:bb:cc", "inet": "192.168.20.31/24", "inet6": "fe80::1/64"},
    ]
    guest = reader.get_guest(1001)
    assert guest["interfaces"][1] == {"name": "eth0", "hwaddr": "bc:24:11:aa:bb:cc", "addresses": ["192.168.20.31/24", "fe80::1/64"]}
    assert guest["config"] == {"hostname": "guest-nw"}


def test_a_vm_reads_its_addresses_from_the_guest_agent():
    reader, endpoint = _reader("qemu")
    endpoint.agent.return_value.get.return_value = {
        "result": [{"name": "ens18", "hardware-address": "bc:24", "ip-addresses": [{"ip-address": "10.0.0.20", "prefix": 24}]}]
    }
    assert reader.get_guest(1001)["interfaces"] == [{"name": "ens18", "hwaddr": "bc:24", "addresses": ["10.0.0.20/24"]}]
    endpoint.agent.assert_called_with("network-get-interfaces")


def test_no_agent_does_not_break_get_guest():
    reader, endpoint = _reader("qemu")
    endpoint.agent.return_value.get.side_effect = RuntimeError("QEMU guest agent is not running")
    guest = reader.get_guest(1001)
    assert "error" in guest["interfaces"] and guest["config"] == {"hostname": "guest-nw"}


def test_a_stopped_guest_has_no_interfaces_to_read():
    reader, endpoint = _reader("lxc", status="stopped")
    assert reader.get_guest(1001)["interfaces"] == []
    endpoint.interfaces.get.assert_not_called()
