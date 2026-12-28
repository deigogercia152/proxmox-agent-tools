"""Apply control: timeouts, cancel, per-target locks, stale and replaced plans, firewall warning."""

import json
import os
import stat
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.writer import NoteWriter
from app.inventory.targets import Inventory, parse_inventory
from app.main import create_app
from app.plans.ansible_cli import CANCELLED, TIMED_OUT, AnsibleCli
from app.plans.service import PlanService

KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}

INVENTORY = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {
                "vars": {"ib_kind": "vm"},
                "hosts": {
                    "media": {"ansible_host": "10.0.0.20", "ib_vmid": 110},
                    "nas": {"ansible_host": "10.0.0.30", "ib_vmid": 120},
                },
            },
        }
    }
}


def _callback(host, failed=False, message=""):
    result = {"action": "ansible.builtin.copy", "changed": True}
    if failed:
        result.update(failed=True, msg=message)
    return json.dumps(
        {
            "plays": [{"play": {"name": "p"}, "tasks": [{"task": {"name": "t"}, "hosts": {host: result}}]}],
            "stats": {host: {"ok": 1, "changed": 1, "failures": int(failed), "unreachable": 0}},
        }
    )


class ScriptedAnsible:
    """Rehearsals succeed; each apply does what `apply` says: 'ok', 'timeout', 'task_timeout' or 'block'."""

    def __init__(self):
        self.apply = "ok"
        self.started = threading.Event()
        self.release = threading.Event()

    def run(self, bundle, check, cancel=None):
        host = json.loads((bundle / "plan.json").read_text())["targets"][0]
        if check or self.apply == "ok":
            return 0, _callback(host)
        if self.apply == "timeout":
            return TIMED_OUT, '{"error": "ansible-playbook timed out after 5 s and was killed"}'
        if self.apply == "task_timeout":
            return 2, _callback(host, failed=True, message="The ansible task timed out after 600 seconds.")
        self.started.set()  # "block": hang like a dead SSH session until cancelled or released
        while not (cancel is not None and cancel.is_set()) and not self.release.is_set():
            time.sleep(0.01)
        return (CANCELLED, '{"error": "cancelled"}') if cancel is not None and cancel.is_set() else (0, _callback(host))


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    ansible, clock = ScriptedAnsible(), Clock()
    plans = PlanService(
        data_dir=tmp_path / "runner",
        inventory=lambda: Inventory(parse_inventory(INVENTORY), (), ()),
        runner=ansible,
        secrets=type("S", (), {"ensure": lambda self, refs: ("", [])})(),
        notes=NoteWriter(vault),
        background=True,
        clock=clock,
        max_age_hours=24,
    )
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), plans=plans))
    return client, ansible, clock


def _propose(client, host, title="Change a file", playbook=None, **extra):
    playbook = playbook or f"- hosts: {host}\n  tasks:\n    - name: t\n      ansible.builtin.copy: {{content: x, dest: /etc/x}}\n"
    body = {"title": title, "playbook": playbook, **extra}
    if host == "pve":
        body["phase"] = "1/1"
    response = client.post("/plans", json=body, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _approve(client, plan):
    return client.post(f"/plans/{plan['id']}/approve", json={"hash": plan["hash"]}, headers=AUTH)


def _wait(client, plan_id, statuses=("applied", "failed", "cancelled")):
    for _ in range(500):
        state = client.get(f"/plans/{plan_id}", headers=AUTH).json()
        if state["status"] in statuses:
            return state
        time.sleep(0.01)
    raise AssertionError(f"plan {plan_id} still {state['status']}")


def test_a_timed_out_apply_ends_failed_timeout_and_frees_its_target(env):
    client, ansible, _ = env
    ansible.apply = "timeout"
    first = _propose(client, "media")
    assert _approve(client, first).status_code == 200
    state = _wait(client, first["id"])
    assert state["status"] == "failed" and state["failure"] == "timeout"
    assert "timed out" in state["error"]
    ansible.apply = "ok"
    second = _propose(client, "media", title="Change it again")
    assert _approve(client, second).status_code == 200  # no restart needed: the lock is free
    assert _wait(client, second["id"])["status"] == "applied"


def test_a_task_timeout_from_ansible_also_ends_failed_timeout(env):
    client, ansible, _ = env
    ansible.apply = "task_timeout"
    plan = _propose(client, "media")
    _approve(client, plan)
    state = _wait(client, plan["id"])
    assert (state["status"], state["failure"]) == ("failed", "timeout")


def test_cancel_kills_a_running_apply_and_frees_the_target(env):
    client, ansible, _ = env
    ansible.apply = "block"
    plan = _propose(client, "media")
    _approve(client, plan)
    assert ansible.started.wait(5)
    assert client.post(f"/plans/{plan['id']}/cancel", headers=AUTH).status_code == 200
    state = _wait(client, plan["id"])
    assert state["status"] == "cancelled"
    assert client.get("/plans/active", headers=AUTH).json()["plans"] == []


def test_cancel_of_a_rehearsed_plan_stops_it_from_being_applied(env):
    client, _, _ = env
    plan = _propose(client, "media")
    assert client.post(f"/plans/{plan['id']}/cancel", headers=AUTH).json()["status"] == "cancelled"
    assert _approve(client, plan).status_code == 409


def test_cancel_of_a_finished_plan_is_refused(env):
    client, _, _ = env
    plan = _propose(client, "media")
    _approve(client, plan)
    _wait(client, plan["id"])
    assert client.post(f"/plans/{plan['id']}/cancel", headers=AUTH).status_code == 409


def test_a_hung_plan_locks_only_its_own_targets(env):
    client, ansible, _ = env
    ansible.apply = "block"
    hung = _propose(client, "media")
    _approve(client, hung)
    assert ansible.started.wait(5)
    try:
        same = _propose(client, "media", title="Another media change")
        refused = _approve(client, same)
        assert refused.status_code == 409 and hung["id"] in refused.json()["detail"]
        active = client.get("/plans/active", headers=AUTH).json()["plans"]
        assert [(p["id"], p["targets"]) for p in active] == [(hung["id"], ["media"])]
        ansible.apply = "ok"
        other = _propose(client, "nas")
        assert _approve(client, other).status_code == 200
        assert _wait(client, other["id"])["status"] == "applied"
    finally:
        ansible.release.set()


def test_a_host_plan_waits_for_every_running_plan(env):
    client, ansible, _ = env
    ansible.apply = "block"
    hung = _propose(client, "media")
    _approve(client, hung)
    assert ansible.started.wait(5)
    try:
        host = _propose(client, "pve")
        assert _approve(client, host).status_code == 409
    finally:
        ansible.release.set()


def test_applying_a_replaced_plan_says_which_plan_replaced_it(env):
    client, _, _ = env
    old = _propose(client, "media")
    new = _propose(client, "media", title="Change a file, v2", revises=old["id"])
    response = _approve(client, old)
    assert response.status_code == 409
    assert "superseded" in response.json()["detail"] and new["id"] in response.json()["detail"]


def test_an_old_rehearsal_is_marked_and_refused(env):
    client, _, clock = env
    plan = _propose(client, "media")
    assert "stale" not in client.get(f"/plans/{plan['id']}", headers=AUTH).json()
    clock.now += 25 * 3600
    state = client.get(f"/plans/{plan['id']}", headers=AUTH).json()
    assert state["stale"] is True and "Old plan" in state["dialog"]
    response = _approve(client, plan)
    assert response.status_code == 409 and "propose it again" in response.json()["detail"]
    assert client.get(f"/plans/{plan['id']}", headers=AUTH).json()["status"] == "checked"


def test_a_plan_that_touches_nftables_carries_a_firewall_warning(env):
    client, _, _ = env
    playbook = (
        "- hosts: media\n  tasks:\n    - name: rules\n"
        "      ansible.builtin.copy: {src: files/nftables.conf, dest: /etc/nftables.conf}\n"
    )
    plan = _propose(client, "media", playbook=playbook, files={"files/nftables.conf": "table inet f {}"})
    assert plan["warnings"] and "firewall" in plan["warnings"][0]
    assert "firewall" in plan["dialog"]
    assert _propose(client, "nas")["warnings"] == []


# --- AnsibleCli against a real process tree ---------------------------------------------------


def _fake_playbook(tmp_path, monkeypatch, body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ansible-playbook"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    bundle = tmp_path / "plan" / "bundle"
    bundle.mkdir(parents=True)
    return bundle


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_the_plan_timeout_kills_ansible_and_its_ssh_children(tmp_path, monkeypatch):
    # A child that ignores the parent dying, like an ssh session stuck on a dropped connection.
    bundle = _fake_playbook(tmp_path, monkeypatch, f"sleep 60 &\necho $! > {tmp_path}/child.pid\nwait\n")
    cli = AnsibleCli(tmp_path / "vault_password", apply_timeout=1, poll_seconds=0.05)
    started = time.monotonic()
    code, out = cli.run(bundle, check=False)
    assert code == TIMED_OUT and "timed out" in out
    assert time.monotonic() - started < 15
    child = int((tmp_path / "child.pid").read_text())
    for _ in range(100):
        if not _alive(child):
            break
        time.sleep(0.05)
    assert not _alive(child)
    assert not (bundle / ".apply.stdout").exists()  # run output stays outside the hashed bundle


def test_cancel_kills_a_running_ansible(tmp_path, monkeypatch):
    bundle = _fake_playbook(tmp_path, monkeypatch, "sleep 60\n")
    cli = AnsibleCli(tmp_path / "vault_password", poll_seconds=0.05)
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    code, _ = cli.run(bundle, check=False, cancel=cancel)
    assert code == CANCELLED


def test_a_normal_run_returns_its_output_and_exit_code(tmp_path, monkeypatch):
    bundle = _fake_playbook(tmp_path, monkeypatch, 'echo \'{"plays": []}\'\nexit 0\n')
    assert AnsibleCli(tmp_path / "vault_password").run(bundle, check=True) == (0, '{"plays": []}\n')


def test_the_runner_sets_ssh_keepalives_and_the_task_timeout():
    env = AnsibleCli(__import__("pathlib").Path("/v"), task_timeout=600).env(__import__("pathlib").Path("/b"))
    assert "ServerAliveInterval=15" in env["ANSIBLE_SSH_ARGS"] and "ServerAliveCountMax=4" in env["ANSIBLE_SSH_ARGS"]
    assert "ConnectTimeout=" in env["ANSIBLE_SSH_ARGS"]
    assert env["ANSIBLE_TASK_TIMEOUT"] == "600"
