"""Read-only view of the Proxmox cluster. The token used here must only hold PVEAuditor."""

from typing import Any, Protocol

from proxmoxer import ProxmoxAPI

from ..core.config import Settings


class GuestNotFound(Exception):
    pass


class ProxmoxReader(Protocol):
    def cluster_overview(self) -> dict[str, Any]: ...
    def list_guests(self) -> list[dict[str, Any]]: ...
    def get_guest(self, vmid: int) -> dict[str, Any]: ...
    def get_task_status(self, upid: str) -> dict[str, Any]: ...


_GUEST_FIELDS = ("vmid", "name", "type", "node", "status", "pool", "maxcpu", "maxmem", "maxdisk", "uptime", "tags")
_NODE_FIELDS = ("node", "status", "cpu", "maxcpu", "mem", "maxmem", "uptime")
_NET_FIELDS = ("iface", "type", "active", "cidr", "gateway", "bridge_ports", "bridge_vlan_aware", "comments")
_STORAGE_FIELDS = ("storage", "type", "content", "active", "shared", "used", "total")


def _pick(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: item[k] for k in fields if k in item}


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
        pools = [
            {"poolid": p["poolid"], "members": [m.get("vmid") for m in self._api.pools(p["poolid"]).get().get("members", [])]}
            for p in self._api.pools.get()
        ]
        return {"version": self._api.version.get(), "nodes": nodes, "pools": pools}

    def list_guests(self) -> list[dict[str, Any]]:
        return [_pick(r, _GUEST_FIELDS) for r in self._api.cluster.resources.get(type="vm")]

    def get_guest(self, vmid: int) -> dict[str, Any]:
        guest = next((g for g in self.list_guests() if g.get("vmid") == vmid), None)
        if guest is None:
            raise GuestNotFound(f"Guest {vmid} not found")
        kind, node = guest["type"], guest["node"]  # kind is "qemu" or "lxc"
        endpoint = getattr(self._api.nodes(node), kind)(vmid)
        return {
            **guest,
            "current": endpoint.status.current.get(),
            "config": endpoint.config.get(),
        }

    def get_task_status(self, upid: str) -> dict[str, Any]:
        # UPID format: UPID:<node>:<pid>:<pstart>:<starttime>:<type>:<id>:<user>:
        parts = upid.split(":")
        if len(parts) < 3 or parts[0] != "UPID":
            raise ValueError("Invalid UPID")
        return self._api.nodes(parts[1]).tasks(upid).status.get()
