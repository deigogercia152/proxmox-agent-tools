from pathlib import Path

import pytest

from app.inventory.targets import Inventory, parse_inventory
from app.plans.safety import ProxmoxSnapshots, SafetyHooks, SnapshotFailed

INV = parse_inventory(
    {
        "all": {
            "children": {
                "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
                "vms": {
                    "vars": {"ib_kind": "vm"},
                    "hosts": {
                        "media": {"ansible_host": "10.0.0.20", "ib_vmid": 110},
                        "gpu": {"ansible_host": "10.0.0.21", "ib_vmid": 111},
                    },
                },
            }
        }
    }
)


class FakeSnapshots:
    def __init__(self, supported=(110,), fail=()):
        self.supported_ids, self.fail, self.created, self.rolled = set(supported), set(fail), [], []

    def supported(self, vmid):
        return vmid in self.supported_ids

    def create(self, vmid, name, description):
        if vmid in self.fail:
            raise RuntimeError("storage full")
        self.created.append((vmid, name))

    def rollback(self, vmid, name):
        self.rolled.append((vmid, name))


class FakeTransport:
    def __init__(self):
        self.calls = []

    def run(self, address, command, user=None):
        self.calls.append((address, command))
        return 0, f"content of {command.split('=')[-1]}", ""


def hooks(tmp_path, snapshots=None, catalog_run=None):
    return SafetyHooks(
        inventory=lambda: Inventory(INV),
        snapshots=snapshots,
        transport=FakeTransport(),
        catalog_run=catalog_run,
        data_dir=tmp_path,
    )


def test_plan_lists_which_guests_can_be_snapshotted(tmp_path):
    h = hooks(tmp_path, FakeSnapshots(supported=(110,)))
    planned, impossible = h.plan_snapshots([INV["media"], INV["gpu"], INV["pve"]])
    assert planned == ["media"]
    assert impossible == ["gpu (storage does not support snapshots)", "pve (host: config files backed up instead)"]


def test_snapshot_before_apply_and_host_config_backup(tmp_path):
    snaps = FakeSnapshots(supported=(110,))
    h = hooks(tmp_path, snaps)
    taken = h.snapshot("abcdef0123456789", [INV["media"], INV["pve"]])
    assert snaps.created == [(110, "ib-abcdef0123456789")]
    backup = taken[1]
    assert "/etc/network/interfaces" in backup["backup"]
    saved = Path(backup["backup_dir"]) / "etc__network__interfaces"
    assert saved.read_text() == "content of /etc/network/interfaces"


def test_a_failed_snapshot_stops_the_apply(tmp_path):
    h = hooks(tmp_path, FakeSnapshots(supported=(110,), fail=(110,)))
    with pytest.raises(SnapshotFailed, match="nothing was applied"):
        h.snapshot("abcdef0123456789", [INV["media"]])


def test_rollback_restores_guest_snapshots_and_never_the_host(tmp_path):
    snaps = FakeSnapshots()
    results = hooks(tmp_path, snaps).rollback(
        [{"target": "media", "vmid": 110, "snapshot": "ib-x"}, {"target": "pve", "backup": [], "backup_dir": "/x"}]
    )
    assert snaps.rolled == [(110, "ib-x")]
    assert [r["ok"] for r in results] == [True, False]


def test_health_checks_compare_the_http_status(tmp_path):
    answers = {8080: "HTTP/1.1 200 OK\r\nServer: x\r\n", 9000: "HTTP/1.1 502 Bad Gateway\r\n"}

    def catalog_run(target, op, args):
        assert op == "http_check"
        return {"stdout": answers.get(args["port"], ""), "stderr": "curl: (7) refused"}

    results = hooks(tmp_path, catalog_run=catalog_run).health(
        [{"target": "media", "port": 8080}, {"target": "media", "port": 9000}, {"target": "media", "port": 1}]
    )
    assert [r["ok"] for r in results] == [True, False, False]
    assert results[1]["status"] == 502
    assert "refused" in results[2]["error"]


class FakeApi:
    """Just enough of proxmoxer for ProxmoxSnapshots."""

    @property
    def cluster(self):
        class Resources:
            def get(self, type):
                return [{"vmid": 110, "node": "pve", "type": "qemu"}, {"vmid": 105, "node": "pve", "type": "qemu"}]

        class Cluster:
            resources = Resources()

        return Cluster()


def test_protected_guests_are_never_snapshotted_or_rolled_back():
    snaps = ProxmoxSnapshots(FakeApi(), protected_vmids=(105,))
    with pytest.raises(SnapshotFailed, match="protected"):
        snaps.create(105, "ib-x", "d")
    with pytest.raises(SnapshotFailed, match="protected"):
        snaps.rollback(105, "ib-x")


def test_health_checks_pass_the_host_only_when_given(tmp_path):
    calls = []

    def catalog_run(target, op, args):
        calls.append(args)
        return {"stdout": "HTTP/1.1 200 OK\r\n", "stderr": ""}

    hooks(tmp_path, catalog_run=catalog_run).health(
        [{"target": "media", "port": 8080, "host": "10.90.0.40", "path": "/alive"}, {"target": "media", "port": 80}]
    )
    assert calls == [{"port": 8080, "path": "/alive", "host": "10.90.0.40"}, {"port": 80, "path": "/"}]


class PruningSnapshots(FakeSnapshots):
    def __init__(self, fail_prune=False):
        super().__init__(supported=(110,))
        self.fail_prune, self.pruned = fail_prune, []

    def prune(self, vmid, keep):
        if self.fail_prune:
            raise RuntimeError("locked")
        self.pruned.append((vmid, keep))
        return ["ib-old"]


def test_snapshot_retention_prunes_older_runner_snapshots_after_taking_one(tmp_path):
    snaps = PruningSnapshots()
    h = SafetyHooks(
        inventory=lambda: Inventory(INV), snapshots=snaps, transport=FakeTransport(), catalog_run=None,
        data_dir=tmp_path, snapshot_keep=2,
    )  # fmt: skip
    taken = h.snapshot("p1", [INV["media"]])
    assert snaps.created == [(110, "ib-p1")] and snaps.pruned == [(110, 2)]
    assert taken == [{"target": "media", "vmid": 110, "snapshot": "ib-p1", "pruned": ["ib-old"]}]


def test_a_failed_prune_never_blocks_the_apply(tmp_path):
    h = SafetyHooks(
        inventory=lambda: Inventory(INV), snapshots=PruningSnapshots(fail_prune=True), transport=FakeTransport(),
        catalog_run=None, data_dir=tmp_path, snapshot_keep=2,
    )  # fmt: skip
    assert "locked" in h.snapshot("p1", [INV["media"]])[0]["prune_error"]


def test_without_retention_nothing_is_pruned(tmp_path):
    snaps = PruningSnapshots()
    taken = hooks(tmp_path, snaps).snapshot("p1", [INV["media"]])
    assert snaps.pruned == [] and taken == [{"target": "media", "vmid": 110, "snapshot": "ib-p1"}]


class SnapshotApi(FakeApi):
    def __init__(self):
        self.deleted = []
        api = self

        class Snapshot:
            def get(self):
                return [
                    {"name": "current"},
                    {"name": "ib-a", "snaptime": 1},
                    {"name": "ib-b", "snaptime": 3},
                    {"name": "manual", "snaptime": 0},
                    {"name": "ib-c", "snaptime": 2},
                ]

            def __call__(self, name):
                class One:
                    def delete(self):
                        api.deleted.append(name)
                        return "UPID:del"

                return One()

        class Guest:
            snapshot = Snapshot()

        class Tasks:
            def __call__(self, upid):
                class Status:
                    def get(self):
                        return {"status": "stopped", "exitstatus": "OK"}

                class Task:
                    status = Status()

                return Task()

        class Node:
            def qemu(self, vmid):
                return Guest()

            tasks = Tasks()

        self._node = Node()

    def nodes(self, node):
        return self._node


def test_prune_deletes_only_the_oldest_runner_snapshots():
    api = SnapshotApi()
    assert ProxmoxSnapshots(api, protected_vmids=(105,)).prune(110, keep=2) == ["ib-a"]
    assert api.deleted == ["ib-a"]
    with pytest.raises(SnapshotFailed, match="protected"):
        ProxmoxSnapshots(api, protected_vmids=(105,)).prune(105, keep=2)
