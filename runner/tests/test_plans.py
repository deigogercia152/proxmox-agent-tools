import json
import os

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.writer import NoteWriter
from app.inventory.targets import Inventory, parse_inventory
from app.main import create_app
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
                    "management": {"ansible_host": "10.0.0.5", "ib_vmid": 105},
                    "media": {"ansible_host": "10.0.0.20", "ib_vmid": 110},
                },
            },
            "lxcs": {"vars": {"ib_kind": "lxc", "ib_via": "pve"}, "hosts": {"dns": {"ib_vmid": 101}}},
        }
    }
}

CALLBACK = {
    "plays": [
        {
            "play": {"name": "vw"},
            "tasks": [
                {
                    "task": {"name": "compose file"},
                    "hosts": {
                        "media": {
                            "action": "ansible.builtin.template",
                            "changed": True,
                            "diff": [{"before": "", "after": "image: vw\n", "before_header": "c.yml", "after_header": "c.yml"}],
                        }
                    },
                },
                {"task": {"name": "restart"}, "hosts": {"media": {"action": "ansible.builtin.command", "skipped": True}}},
            ],
        }
    ],
    "stats": {"media": {"ok": 2, "changed": 1, "failures": 0, "unreachable": 0}},
}

PLAYBOOK = """
- hosts: media
  tasks:
    - name: compose file
      ansible.builtin.template: {src: files/c.yml.j2, dest: /opt/stacks/vw/c.yml}
    - name: env
      ansible.builtin.copy: {content: "T={{ secret_vw_token }}", dest: /opt/stacks/vw/.env}
      no_log: true
      diff: false
    - name: restart
      ansible.builtin.command: docker compose up -d
"""


class FakeAnsible:
    def __init__(self):
        self.calls = []
        self.apply_fails = False
        self.hooks = None  # shares the hooks' event log, so apply order is observable

    def run(self, bundle, check, cancel=None):
        self.calls.append((bundle, check))
        if not check and self.hooks is not None:
            self.hooks.events.append("apply")
        data = json.loads(json.dumps(CALLBACK))
        if not check and self.apply_fails:
            data["stats"]["media"]["failures"] = 1
            return 2, json.dumps(data)
        return 0, "PLAY RECAP noise\n" + json.dumps(data)


class FakeSecrets:
    def __init__(self):
        self.seen = set()

    def ensure(self, refs):
        self.seen |= refs
        return "".join(f"{r}: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  00\n" for r in sorted(refs)), sorted(refs)


class FakeHooks:
    def __init__(self):
        self.events = []
        self.fail_snapshot = False

    def plan_snapshots(self, targets):
        return [t.name for t in targets], []

    def snapshot(self, plan_id, targets):
        if self.fail_snapshot:
            raise RuntimeError("Snapshot of media failed, nothing was applied")
        self.events.append("snapshot")
        return [{"target": t.name, "vmid": t.vmid, "snapshot": f"ib-{plan_id}"} for t in targets]

    def rollback(self, taken):
        self.events.append("rollback")
        return [{**t, "ok": True} for t in taken]

    def health(self, checks):
        self.events.append("health")
        return [{**c, "ok": c["port"] != 9999} for c in checks]


@pytest.fixture
def env(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    (vault / "buenas-practicas").mkdir()
    ansible, recorded, hooks = FakeAnsible(), [], FakeHooks()
    ansible.hooks = hooks
    plans = PlanService(
        data_dir=tmp_path / "runner",
        inventory=lambda: Inventory(parse_inventory(INVENTORY), (105,), ("10.0.0.5",)),
        runner=ansible,
        secrets=FakeSecrets(),
        notes=NoteWriter(vault),
        protected_vmids=(105,),
        protected_addresses=("10.0.0.5",),
        recorder=lambda plan_id, root, state: recorded.append(plan_id) or f"plans/{plan_id}",
        background=False,
        hooks=hooks,
    )
    client = TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), plans=plans))
    return client, ansible, vault, tmp_path / "runner" / "plans", recorded


def _propose(client, **extra):
    body = {
        "title": "Deploy Vaultwarden",
        "playbook": PLAYBOOK,
        "files": {"files/c.yml.j2": "image: vaultwarden/server:1.32.0"},
        "doc_note": "documentacion/services/vaultwarden.md",
        "doc_content": "# Vaultwarden\n",
        **extra,
    }
    return client.post("/plans", json=body, headers=AUTH)


def _approve(client, plan):
    return client.post(f"/plans/{plan['id']}/approve", json={"hash": plan["hash"]}, headers=AUTH).json()


def _task(plan, name):
    return next(t for t in plan["check"]["tasks"] if t["task"] == name)


def test_propose_only_rehearses(env):
    client, ansible, _, _, _ = env
    plan = _propose(client).json()
    assert plan["status"] == "checked" and plan["tier"] == "service" and plan["targets"] == ["media"]
    assert [check for _, check in ansible.calls] == [True]


def test_the_dialog_is_built_from_the_real_rehearsal_output(env):
    client, _, _, _, _ = env
    plan = _propose(client).json()
    # The diff comes from the rehearsal callback, not from the playbook the model wrote.
    assert _task(plan, "compose file")["status"] == "changed"
    assert "+image: vw" in _task(plan, "compose file")["diff"]
    assert _task(plan, "restart")["unpredictable"] is True  # command: check mode cannot predict it
    dialog = plan["dialog"]
    for shown in ("compose file", "+image: vw", "restart", "documentacion/services/vaultwarden.md"):
        assert shown in dialog


def test_the_bundle_inventory_only_holds_the_plan_targets(env):
    client, _, _, plans_dir, _ = env
    plan = _propose(client).json()
    text = (plans_dir / plan["id"] / "bundle" / "inventory.yml").read_text(encoding="utf-8")
    assert set(json.loads(text)["all"]["hosts"]) == {"media"}  # rendered as JSON, which is valid YAML
    assert "10.0.0.5" not in text  # the management address never reaches a bundle


def test_approve_applies_the_exact_bundle_writes_the_doc_and_records_it(env):
    client, ansible, vault, _, recorded = env
    plan = _propose(client).json()
    done = _approve(client, plan)
    assert done["status"] == "applied"
    assert [check for _, check in ansible.calls] == [True, False]
    assert ansible.calls[0][0] == ansible.calls[1][0]  # same frozen bundle
    assert (vault / "documentacion" / "services" / "vaultwarden.md").read_bytes() == b"# Vaultwarden\n"
    assert recorded == [plan["id"]]
    again = client.post(f"/plans/{plan['id']}/approve", json={"hash": plan["hash"]}, headers=AUTH)
    assert again.status_code == 409


def test_approval_is_bound_to_the_hash_and_the_bytes_on_disk(env):
    client, ansible, _, plans_dir, _ = env
    plan = _propose(client).json()
    wrong = client.post(f"/plans/{plan['id']}/approve", json={"hash": "0" * 64}, headers=AUTH)
    assert wrong.status_code == 409
    playbook = plans_dir / plan["id"] / "bundle" / "playbook.yml"
    os.chmod(playbook, 0o644)
    playbook.write_text(playbook.read_text() + "\n# changed after the rehearsal\n")
    tampered = client.post(f"/plans/{plan['id']}/approve", json={"hash": plan["hash"]}, headers=AUTH)
    assert tampered.status_code == 409
    assert [check for _, check in ansible.calls] == [True]


def test_rejected_plans_cannot_be_approved_and_revisions_supersede(env):
    client, _, _, _, _ = env
    first = _propose(client).json()
    second = _propose(client, title="Deploy Vaultwarden v2", revises=first["id"]).json()
    assert client.get(f"/plans/{first['id']}", headers=AUTH).json()["status"] == "superseded"
    assert client.post(f"/plans/{second['id']}/reject", headers=AUTH).json()["status"] == "rejected"
    assert client.post(f"/plans/{second['id']}/approve", json={"hash": second["hash"]}, headers=AUTH).status_code == 409


def test_a_failed_apply_stops_and_is_reported(env):
    client, ansible, vault, _, recorded = env
    ansible.apply_fails = True
    plan = _propose(client).json()
    done = _approve(client, plan)
    assert done["status"] == "failed" and done["error"]
    assert not (vault / "documentacion" / "services" / "vaultwarden.md").exists()
    assert recorded == []


# Each needle is a stable fragment that identifies WHICH rule refused the plan (a target
# name, a setting, a folder), so a case cannot pass because some other rule tripped first.
@pytest.mark.parametrize(
    ("override", "needle"),
    [
        pytest.param(
            {"playbook": "- hosts: management\n  tasks: [{debug: {msg: 1}}]"}, "management", id="management-vm"
        ),
        pytest.param({"playbook": "- hosts: dns\n  tasks: [{debug: {msg: 1}}]"}, "ALLOW_PCT_REMOTE", id="pct-lxc"),
        pytest.param({"playbook": "- hosts: pve\n  tasks: [{apt: {name: x}}]"}, "phase", id="host-without-phase"),
        pytest.param({"doc_note": "buenas-practicas/x.md"}, "documentacion/", id="doc-outside-docs-folder"),
        pytest.param(
            {"playbook": "- hosts: media\n  tasks: [{debug: {msg: \"{{ lookup('pipe','id') }}\"}}]"},
            "lookup",
            id="lookup-on-runner",
        ),
        pytest.param({"playbook": "hosts: [unclosed"}, "YAML", id="invalid-yaml"),
        pytest.param({"files": {"ansible.cfg": "[defaults]"}}, "ansible.cfg", id="file-outside-files-dir"),
    ],
)
def test_refused_plans_never_reach_ansible(env, override, needle):
    client, ansible, _, _, _ = env
    response = _propose(client, **override)
    assert response.status_code == 422
    assert any(needle in e for e in response.json()["detail"]["errors"]), response.json()
    assert ansible.calls == []


def test_confirm_text_is_short_and_bound_to_the_hash(env):
    client, _, _, _, _ = env
    plan = _propose(client, health_checks=[{"target": "media", "port": 8080}]).json()
    confirm = plan["confirm"]
    # The approval dialog cannot scroll: it names the plan, its targets, snapshots and
    # unpredictable tasks, and leaves the diffs to the full report.
    assert plan["hash"][:16] in confirm and plan["id"] in confirm
    assert "media" in confirm and "snapshot" in confirm.lower() and "restart" in confirm
    assert "+image: vw" not in confirm
    assert len(confirm.splitlines()) <= 15


def test_host_plans_are_highlighted_and_need_a_phase(env):
    client, _, _, _, _ = env
    plan = _propose(client, playbook="- hosts: pve\n  tasks: [{apt: {name: x}}]", phase="1/2").json()
    assert plan["tier"] == "host"
    assert "HOST" in plan["dialog"] and "HOST" in plan["confirm"]


def test_plans_need_the_write_key(env):
    client, ansible, _, _, _ = env
    assert client.post("/plans", json={"title": "Deploy", "playbook": PLAYBOOK}).status_code == 401
    assert ansible.calls == []


def test_snapshot_comes_before_apply_and_health_after(env):
    client, ansible, _, _, _ = env
    plan = _propose(client, health_checks=[{"target": "media", "port": 8080}]).json()
    assert plan["snapshots"] == ["media"]
    done = _approve(client, plan)
    assert ansible.hooks.events == ["snapshot", "apply", "health"]
    assert done["snapshots_taken"][0]["snapshot"] == f"ib-{plan['id']}"
    assert done["status"] == "applied"


def test_a_failed_snapshot_means_nothing_is_applied(env):
    client, ansible, vault, _, recorded = env
    ansible.hooks.fail_snapshot = True
    plan = _propose(client).json()
    done = _approve(client, plan)
    assert done["status"] == "failed"
    assert [check for _, check in ansible.calls] == [True]
    assert not (vault / "documentacion" / "services" / "vaultwarden.md").exists()
    assert recorded == []


def test_unhealthy_services_are_reported(env):
    client, _, _, _, _ = env
    plan = _propose(client, health_checks=[{"target": "media", "port": 9999}]).json()
    assert _approve(client, plan)["status"] == "applied_unhealthy"


def test_rollback_shows_the_snapshots_and_needs_the_plan_hash(env):
    client, ansible, _, _, _ = env
    plan = _propose(client).json()
    assert client.get(f"/plans/{plan['id']}/rollback", headers=AUTH).status_code == 409  # nothing applied yet
    _approve(client, plan)
    preview = client.get(f"/plans/{plan['id']}/rollback", headers=AUTH).json()
    assert [s["snapshot"] for s in preview["snapshots"]] == [f"ib-{plan['id']}"]
    assert f"ib-{plan['id']}" in preview["dialog"]  # the human sees which snapshot is restored
    wrong = client.post(f"/plans/{plan['id']}/rollback", json={"hash": "0" * 64}, headers=AUTH)
    assert wrong.status_code == 409 and "rollback" not in ansible.hooks.events
    done = client.post(f"/plans/{plan['id']}/rollback", json={"hash": preview["hash"]}, headers=AUTH).json()
    assert done["status"] == "rolled_back"
    assert ansible.hooks.events[-1] == "rollback"


def test_rollback_waits_while_another_plan_applies_on_the_same_guest(env):
    client, ansible, _, plans_dir, _ = env
    first = _propose(client).json()
    _approve(client, first)
    second = _propose(client, title="Other plan", doc_note="documentacion/other.md").json()
    state_file = plans_dir / second["id"] / "state.json"
    state = json.loads(state_file.read_text())
    state_file.write_text(json.dumps({**state, "status": "applying"}))  # as if its apply were running
    preview = client.get(f"/plans/{first['id']}/rollback", headers=AUTH).json()
    refused = client.post(f"/plans/{first['id']}/rollback", json={"hash": preview["hash"]}, headers=AUTH)
    assert refused.status_code == 409 and second["id"] in refused.json()["detail"]
    assert "rollback" not in ansible.hooks.events


def test_a_plan_title_mentioning_applying_does_not_block_approvals(env):
    # Only a plan whose status is "applying" blocks others, not one that mentions the word.
    client, _, _, _, _ = env
    first = _propose(client, title='Fix "applying" banner').json()
    second = _propose(client, title="Other plan", doc_note="documentacion/other.md").json()
    assert first["status"] == "checked"
    assert _approve(client, second)["status"] == "applied"
