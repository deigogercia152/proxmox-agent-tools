"""Container restart: one guarded action, allowlisted compose projects only, no VM snapshot."""

import json

import pytest
from fastapi.testclient import TestClient

from app.containers.router import build_router
from app.containers.service import ContainerService
from app.inventory.targets import Inventory, parse_inventory
from fastapi import FastAPI

INVENTORY = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {"vars": {"ib_kind": "vm"}, "hosts": {
                "management": {"ansible_host": "10.0.0.5", "ib_vmid": 105},
                "media": {"ansible_host": "10.0.0.20", "ib_vmid": 1001},
            }},
        }
    }
}  # fmt: skip


class FakeExecutor:
    def __init__(self, project="onepacerr", inspect_code=0):
        self.calls = []
        self.project, self.inspect_code = project, inspect_code

    def run(self, target, inv, script, stdin):
        self.calls.append((target.name, script))
        if script.startswith("docker inspect"):
            return self.inspect_code, self.project + "\n", "" if self.inspect_code == 0 else "No such object"
        return 0, "onepacerr\n", ""


@pytest.fixture
def svc(tmp_path):
    executor, busy = FakeExecutor(), set()
    service = ContainerService(
        inventory=lambda: Inventory(parse_inventory(INVENTORY), (105,), ("10.0.0.5",)),
        executor=executor,
        projects=("arr-stack", "onepacerr"),
        log_file=tmp_path / "containers" / "restarts.log",
        busy=lambda name: name in busy,
    )
    app = FastAPI()
    app.include_router(build_router(service))
    return TestClient(app), executor, busy, tmp_path / "containers" / "restarts.log"


def restart(client, dry_run, target="media", container="onepacerr"):
    return client.post("/containers/restart", json={"target": target, "container": container, "dry_run": dry_run})


def test_dry_run_shows_the_plan_and_restarts_nothing(svc):
    client, executor, _, log = svc
    resp = restart(client, True)
    assert resp.status_code == 200
    assert resp.json() == {
        "operation": "restart_container",
        "dry_run": True,
        "plan": {"target": "media", "container": "onepacerr", "compose_project": "onepacerr", "action": "restart", "snapshot": None},
    }
    assert [s for _, s in executor.calls if s.startswith("docker restart")] == []
    assert not log.exists()


def test_restart_runs_docker_restart_once_and_is_logged(svc):
    client, executor, _, log = svc
    resp = restart(client, False)
    assert resp.status_code == 200 and resp.json()["exit_code"] == 0
    assert [s for _, s in executor.calls if s.startswith("docker restart")] == ["docker restart onepacerr"]
    (entry,) = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry["target"] == "media" and entry["container"] == "onepacerr" and entry["exit_code"] == 0


def test_containers_outside_the_allowlisted_projects_are_refused(svc):
    client, executor, _, log = svc
    executor.project = "immich"
    resp = restart(client, False)
    assert resp.status_code == 403 and "immich" in resp.json()["detail"]
    assert [s for _, s in executor.calls if s.startswith("docker restart")] == []
    assert not log.exists()


def test_a_container_that_is_not_there_is_refused(svc):
    client, executor, _, _ = svc
    executor.inspect_code = 1
    assert restart(client, True).status_code == 404


@pytest.mark.parametrize("container", ["--help", "a;b", "a b", "$(id)"])
def test_container_names_are_validated(svc, container):
    client, executor, _, _ = svc
    assert restart(client, True, container=container).status_code == 422
    assert executor.calls == []


@pytest.mark.parametrize("target", ["management", "nowhere"])
def test_protected_or_unknown_targets_are_refused(svc, target):
    client, executor, _, _ = svc
    assert restart(client, True, target=target).status_code in (403, 404)
    assert executor.calls == []


def test_no_restart_while_a_plan_is_applying_on_the_target(svc):
    client, executor, busy, _ = svc
    busy.add("media")
    resp = restart(client, False)
    assert resp.status_code == 409
    assert executor.calls == []


def test_the_route_needs_the_write_key(tmp_path):
    from app.core.config import Settings
    from app.main import create_app

    key = "w" * 40
    client = TestClient(create_app(Settings(api_key=key, vault_dir=tmp_path)))
    body = {"target": "media", "container": "onepacerr", "dry_run": True}
    assert client.post("/containers/restart", json=body).status_code == 401
    # Without the read key (no SSH set up) the runner has no restarts: refused, never run.
    assert client.post("/containers/restart", json=body, headers={"Authorization": f"Bearer {key}"}).status_code == 503
