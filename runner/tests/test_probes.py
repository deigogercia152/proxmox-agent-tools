"""Probe tasks run in the rehearsal only when they are vetted read-only commands."""

import json

import pytest
import yaml
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.writer import NoteWriter
from app.inventory.targets import Inventory, parse_inventory
from app.main import create_app
from app.plans import probe
from app.plans.service import PlanService

from test_plan_apply_control import INVENTORY, ScriptedAnsible

KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}


def _task(name, command, **extra):
    return {"name": name, "ansible.builtin.command": command, "vars": {"ib_probe": True}, **extra}


@pytest.mark.parametrize(
    "command",
    ["pct config 1001", {"argv": ["lxc-info", "-n", "1001", "-iH"]}, "cat /etc/default/grub", "stat /dev/dri/renderD128",
     "systemctl is-active ssh.socket", "apt-cache policy jellyfin", "ip -br addr", "getent passwd jellyfin",
     "getent group render"],
)  # fmt: skip
def test_read_only_commands_become_probes(command):
    plays = [{"hosts": "pve", "tasks": [_task("look", command)]}]
    marked, names, errors = probe.mark(plays)
    assert errors == [] and names == ["look"]
    assert marked[0]["tasks"][0]["check_mode"] is False and marked[0]["tasks"][0]["changed_when"] is False
    assert "check_mode" not in plays[0]["tasks"][0]  # the plan itself is not modified


@pytest.mark.parametrize(
    "task",
    [
        _task("write", "pct set 1001 -onboot 1"),
        _task("secret", "cat /etc/pve/priv/token.cfg"),
        _task("shadow", "cat /etc/shadow"),
        _task("templated", "cat {{ path }}"),
        _task("chdir", "pct list", args={"chdir": "/tmp"}),
        {"name": "shell", "ansible.builtin.shell": "pct config 1001", "vars": {"ib_probe": True}},
        _task("rm", "rm -rf /"),
        _task("two vmids", "pct config 1001 1002"),
        _task("hashes", "getent shadow"),
        _task("group hashes", "getent gshadow root"),
    ],
)
def test_anything_else_marked_as_probe_is_refused(task):
    _, names, errors = probe.mark([{"hosts": "pve", "tasks": [task]}])
    assert names == [] and len(errors) == 1


def test_unmarked_tasks_are_left_alone():
    plays = [{"hosts": "pve", "tasks": [{"name": "c", "ansible.builtin.command": "pct set 1001 -onboot 1"}]}]
    assert probe.mark(plays) == (plays, [], [])


def test_a_tag_marks_a_probe_too_also_inside_a_block():
    plays = [{"hosts": "pve", "tasks": [{"block": [{"name": "t", "ansible.builtin.command": "pct status 1001", "tags": ["ib_probe"]}]}]}]
    assert probe.mark(plays)[1] == ["t"]


# --- through the plan service ---------------------------------------------------------------------

PLAYBOOK = """- hosts: media
  tasks:
    - name: who owns the render node
      ansible.builtin.command: stat -c %g /dev/dri/renderD128
      vars: {ib_probe: true}
      register: render
    - name: use it
      ansible.builtin.debug: {msg: "{{ render.stdout }}"}
"""


@pytest.fixture
def client(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    plans = PlanService(
        data_dir=tmp_path / "runner",
        inventory=lambda: Inventory(parse_inventory(INVENTORY), (), ()),
        runner=ScriptedAnsible(),
        secrets=type("S", (), {"ensure": lambda self, refs: ("", [])})(),
        notes=NoteWriter(vault),
        background=False,
    )
    return TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), plans=plans)), tmp_path / "runner" / "plans"


def test_the_bundle_runs_the_probe_in_check_mode_and_keeps_the_written_playbook(client):
    client, plans_dir = client
    plan = client.post("/plans", json={"title": "GPU group", "playbook": PLAYBOOK}, headers=AUTH).json()
    assert plan["probes"] == ["who owns the render node"]
    bundle = plans_dir / plan["id"] / "bundle"
    tasks = yaml.safe_load((bundle / "playbook.yml").read_text())[0]["tasks"]
    assert tasks[0]["check_mode"] is False and "check_mode" not in tasks[1]
    assert (bundle / "playbook.src.yml").read_text() == PLAYBOOK


def test_a_plan_cannot_write_check_mode_false_itself(client):
    client, _ = client
    bad = PLAYBOOK.replace("vars: {ib_probe: true}", "check_mode: false")
    assert client.post("/plans", json={"title": "Bad probe", "playbook": bad}, headers=AUTH).status_code == 422


def test_a_refused_probe_refuses_the_plan_with_its_reason(client):
    client, _ = client
    bad = PLAYBOOK.replace("stat -c %g /dev/dri/renderD128", "pct set 1001 -onboot 1")
    response = client.post("/plans", json={"title": "Bad probe", "playbook": bad}, headers=AUTH)
    assert response.status_code == 422 and "read-only" in json.dumps(response.json())


def test_the_report_marks_probes_instead_of_flagging_them():
    from app.plans import report

    raw = json.dumps({"plays": [{"play": {"name": "p"}, "tasks": [{"task": {"name": "look"}, "hosts": {"pve": {"action": "ansible.builtin.command", "stdout": "x"}}}]}], "stats": {}})
    entry = report.parse(raw, check=True, probes={"look"})["tasks"][0]
    assert entry["probe"] is True and "unpredictable" not in entry


def test_stat_formats_are_codes_only():
    ok = probe.mark([{"hosts": "pve", "tasks": [_task("s", "stat -L -c %u:%g /dev/dri/renderD128")]}])
    assert ok[2] == []
    bad = probe.mark([{"hosts": "pve", "tasks": [_task("s", "stat --printf=x /dev/dri")]}])
    assert len(bad[2]) == 1


@pytest.mark.parametrize(
    "command",
    ["ip route del default", "ip addr flush dev eth0", "ip -br addr add 10.9.9.9/24 dev eth0", "ip route add 1.2.3.0/24 via 10.0.0.1",
     "systemctl is-active --now x"],
)  # fmt: skip
def test_write_subcommands_of_allowed_families_are_refused(command):
    _, names, errors = probe.mark([{"hosts": "pve", "tasks": [_task("w", command)]}])
    assert names == [] and len(errors) == 1


@pytest.mark.parametrize("command", ["ip addr", "ip -4 addr show", "ip -br addr show dev eth0", "ip route show", "ip route", "ip -6 route list"])
def test_read_forms_of_ip_are_probes(command):
    assert probe.mark([{"hosts": "pve", "tasks": [_task("r", command)]}])[2] == []


@pytest.mark.parametrize("key", [{"environment": {"PATH": "/tmp"}}, {"delegate_to": "pve"}, {"become_user": "postgres"}])
def test_probes_cannot_change_where_or_how_they_run(key):
    _, names, errors = probe.mark([{"hosts": "pve", "tasks": [_task("p", "pct list", **key)]}])
    assert names == [] and len(errors) == 1
