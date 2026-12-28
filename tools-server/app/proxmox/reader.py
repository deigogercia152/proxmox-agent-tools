"""Read-only Proxmox access, with allowlisted guest inspection through the QEMU agent."""

import re
import shlex
import time
from typing import Any, Protocol

from proxmoxer import ProxmoxAPI

from ..core.config import Settings
from ..core.redact import redact


class GuestNotFound(Exception):
    pass


class GuestExecUnavailable(Exception):
    pass


class GuestCommandTimeout(Exception):
    pass


class ProxmoxReader(Protocol):
    def cluster_overview(self) -> dict[str, Any]: ...
    def list_guests(self) -> list[dict[str, Any]]: ...
    def get_guest(self, vmid: int) -> dict[str, Any]: ...
    def get_task_status(self, upid: str) -> dict[str, Any]: ...
    def get_task_log(self, upid: str, limit: int) -> dict[str, Any]: ...
    def read_guest_internals(self, vmid: int, command: str) -> dict[str, Any]: ...


_GUEST_FIELDS = ("vmid", "name", "type", "node", "status", "pool", "maxcpu", "maxmem", "maxdisk", "uptime", "tags")
_NODE_FIELDS = ("node", "status", "cpu", "maxcpu", "mem", "maxmem", "uptime")
_NET_FIELDS = ("iface", "type", "active", "cidr", "gateway", "bridge_ports", "bridge_vlan_aware", "comments")
_STORAGE_FIELDS = ("storage", "type", "content", "active", "shared", "used", "total")
# UPID:<node>:<pid>:<pstart>:<starttime>:<type>:<id>:<user>:
_UPID = re.compile(r"UPID:([A-Za-z0-9][A-Za-z0-9.-]{0,62}):[0-9A-F]{8}:[0-9A-F]{8}:[0-9A-F]{8}:[a-z0-9]{1,32}:[A-Za-z0-9._-]{0,64}:[A-Za-z0-9@!._-]{1,128}:")
_COMMAND_TIMEOUT_SECONDS = 30
_COMMAND_POLL_INTERVAL_SECONDS = 0.25
_MAX_COMMAND_LENGTH = 512
_SAFE_ARGUMENT = re.compile(r"^[A-Za-z0-9_./:=,@+-]+$")
_SAFE_CAT_PATHS = {
    "/etc/hostname",
    "/etc/hosts",
    "/etc/issue",
    "/etc/os-release",
    "/etc/resolv.conf",
    "/proc/cpuinfo",
    "/proc/loadavg",
    "/proc/meminfo",
    "/proc/mounts",
    "/proc/uptime",
    "/proc/version",
}


def _pick(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: item[k] for k in fields if k in item}


def pool_members(api: Any, poolid: str) -> list[dict[str, Any]]:
    """Members of one pool. GET /pools/{poolid} is deprecated since PVE 8.1 (404 on newer
    releases); GET /pools?poolid= returns a one-element list with the members."""
    result = api.pools.get(poolid=poolid)
    pool = result[0] if isinstance(result, list) and result else result
    return pool.get("members", []) if isinstance(pool, dict) else []


def _validate_guest_command(command: str) -> list[str]:
    if not command or len(command) > _MAX_COMMAND_LENGTH:
        raise ValueError(f"Command must be between 1 and {_MAX_COMMAND_LENGTH} characters")
    if any(char in command for char in "|><;&`$\\\n\r"):
        raise ValueError("Shell operators, escapes, and control characters are not allowed")

    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError("Invalid command quoting") from exc

    if not argv:
        raise ValueError("Command cannot be empty")

    executable, *args = argv
    if executable == "cat":
        valid = bool(args) and all(arg in _SAFE_CAT_PATHS for arg in args)
    elif executable == "ls":
        valid = all(
            arg in {"-a", "-l", "-la", "-al", "-d", "--all", "--almost-all", "--directory", "--classify"}
            or (
                _SAFE_ARGUMENT.fullmatch(arg)
                and not arg.startswith("-")
                and ".." not in arg.split("/")
            )
            for arg in args
        )
    elif executable == "ip":
        valid = args in (["a"], ["addr"], ["address"], ["-br", "a"], ["-br", "addr"], ["-br", "address"])
    elif executable == "docker":
        valid = bool(args) and args[0] == "ps" and all(
            arg in {"-a", "--all", "-q"} for arg in args[1:]
        )
    elif executable == "uname":
        valid = args in ([], ["-a"])
    elif executable == "df":
        valid = all(
            arg in {"-h", "--human-readable", "-T"}
            or (
                _SAFE_ARGUMENT.fullmatch(arg)
                and not arg.startswith("-")
                and ".." not in arg.split("/")
            )
            for arg in args
        )
    elif executable == "free":
        valid = args in ([], ["-h"], ["--human"])
    else:
        valid = False

    if not valid:
        raise ValueError("Command or arguments are not in the read-only allowlist")
    return argv


class ProxmoxApiReader:
    def __init__(self, settings: Settings):
        self._api = ProxmoxAPI(
            settings.pve_host,
            user=settings.pve_user,
            token_name=settings.pve_token_name,
            token_value=settings.pve_token_value,
            verify_ssl=settings.pve_verify_ssl,
        )

    def cluster_overview(self) -> dict[str, Any]:
        nodes = []
        for node in self._api.nodes.get():
            entry = _pick(node, _NODE_FIELDS)
            if node.get("status") == "online":
                api_node = self._api.nodes(node["node"])
                entry["network"] = [_pick(n, _NET_FIELDS) for n in api_node.network.get()]
                entry["storage"] = [_pick(s, _STORAGE_FIELDS) for s in api_node.storage.get()]
            nodes.append(entry)
        pools = []
        for p in self._api.pools.get():
            try:
                members = [m.get("vmid") for m in pool_members(self._api, p["poolid"]) if "vmid" in m]
                pools.append({"poolid": p["poolid"], "members": members})
            except Exception as exc:  # one unreadable pool must not hide the rest of the overview
                pools.append({"poolid": p["poolid"], "error": type(exc).__name__})
        return {"version": self._api.version.get(), "nodes": nodes, "pools": pools}

    def list_guests(self) -> list[dict[str, Any]]:
        return [_pick(r, _GUEST_FIELDS) for r in self._api.cluster.resources.get(type="vm")]

    def get_guest(self, vmid: int) -> dict[str, Any]:
        guest = next((g for g in self.list_guests() if g.get("vmid") == vmid), None)
        if guest is None:
            raise GuestNotFound(f"Guest {vmid} not found")
        kind, node = guest["type"], guest["node"]  # kind is "qemu" or "lxc"
        endpoint = getattr(self._api.nodes(node), kind)(vmid)
        current = endpoint.status.current.get()
        return {
            **guest,
            "current": current,
            "config": endpoint.config.get(),
            "interfaces": self._interfaces(endpoint, kind) if current.get("status") == "running" else [],
        }

    @staticmethod
    def _interfaces(endpoint: Any, kind: str) -> list[dict[str, Any]] | dict[str, str]:
        """Interface names, MACs and addresses: /lxc/{id}/interfaces, or the guest agent of a VM."""
        try:
            if kind == "lxc":
                rows = endpoint.interfaces.get()
                return [
                    {"name": r.get("name"), "hwaddr": r.get("hwaddr"), "addresses": [a for a in (r.get("inet"), r.get("inet6")) if a]}
                    for r in rows
                ]
            rows = endpoint.agent("network-get-interfaces").get().get("result", [])
            return [
                {
                    "name": r.get("name"),
                    "hwaddr": r.get("hardware-address"),
                    "addresses": [f"{a.get('ip-address')}/{a.get('prefix')}" for a in r.get("ip-addresses", [])],
                }
                for r in rows
            ]
        except Exception as exc:  # no agent, old Proxmox: the rest of get_guest still answers
            return {"error": f"Interfaces not available ({type(exc).__name__})"}

    def get_task_log(self, upid: str, limit: int = 500) -> dict[str, Any]:
        match = _UPID.fullmatch(upid.strip())
        if not match:
            raise ValueError("Invalid UPID")
        rows = self._api.nodes(match.group(1)).tasks(upid.strip()).log.get(limit=limit)
        lines = [str(r.get("t", "")) for r in rows]
        return {"upid": upid.strip(), "lines": [redact(line) for line in lines], "truncated": len(lines) >= limit}

    def get_task_status(self, upid: str) -> dict[str, Any]:
        # UPID format: UPID:<node>:<pid>:<pstart>:<starttime>:<type>:<id>:<user>:
        parts = upid.split(":")
        if len(parts) < 3 or parts[0] != "UPID":
            raise ValueError("Invalid UPID")
        return self._api.nodes(parts[1]).tasks(upid).status.get()

    def read_guest_internals(self, vmid: int, command: str) -> dict[str, Any]:
        argv = _validate_guest_command(command)
        guest = next((g for g in self.list_guests() if g.get("vmid") == vmid), None)
        if guest is None:
            raise GuestNotFound(f"Guest {vmid} not found")

        kind, node = guest["type"], guest["node"]
        if kind == "lxc":
            raise GuestExecUnavailable(
                "The Proxmox VE native API does not currently provide an LXC exec endpoint"
            )
        if kind != "qemu":
            raise ValueError(f"Unsupported guest type: {kind}")

        agent = self._api.nodes(node).qemu(vmid).agent
        execution = agent.exec.post(command=argv)
        pid = execution["pid"]
        deadline = time.monotonic() + _COMMAND_TIMEOUT_SECONDS

        while time.monotonic() < deadline:
            status = agent("exec-status").get(pid=pid)
            if status.get("exited"):
                return {
                    "vmid": vmid,
                    "type": kind,
                    "command": argv,
                    "exitcode": status.get("exitcode"),
                    "stdout": status.get("out-data", ""),
                    "stderr": status.get("err-data", ""),
                }
            time.sleep(_COMMAND_POLL_INTERVAL_SECONDS)

        raise GuestCommandTimeout(f"Command did not finish within {_COMMAND_TIMEOUT_SECONDS} seconds")
