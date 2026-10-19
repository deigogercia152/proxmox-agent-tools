"""Managed roles (ansible/roles) in every bundle, with the host vars the runner injects for them.

Stdlib only: no ssh-keygen, YAML or Ansible needed.
"""

import json
from pathlib import Path

import pytest

import app.catalog.ib_diag as ib_diag_module
from app.core.keys import KeyUnavailable, PublicKeys
from app.docs.writer import NoteWriter
from app.inventory.targets import Inventory, parse_inventory
from app.plans import bundle
from app.plans.service import PlanRejected, PlanService, PlanInput

INVENTORY = {
    "all": {
        "children": {
            "proxmox": {"hosts": {"pve": {"ansible_host": "10.0.0.2", "ib_kind": "host"}}},
            "vms": {
                "vars": {"ib_kind": "vm"},
                "hosts": {"media": {"ansible_host": "10.0.0.20", "ib_vmid": 110}},
            },
        }
    }
}
READ_PUB = "ssh-ed25519 AAAAREAD"
WRITE_PUB = "ssh-ed25519 AAAAWRITE"


def inventory():
    return Inventory(parse_inventory(INVENTORY))


def fake_keygen(calls):
    def run(path):
        calls.append(Path(path).name)
        return {"diag_ssh_key": READ_PUB + " runner-read\n", "ansible_ssh_key": WRITE_PUB + " runner-write\n"}[Path(path).name]

    return run


def ssh_dir(tmp_path, *names):
    path = tmp_path / "ssh"
    path.mkdir()
    for name in names:
        (path / name).write_text("PRIVATE")
    return path


def role(root: Path, name: str, body: str = "- name: x\n  ansible.builtin.debug: {}\n"):
    tasks = root / name / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "main.yml").write_text(body)


# --- keys --------------------------------------------------------------------------


def test_public_key_is_derived_once_and_drops_the_comment(tmp_path):
    calls = []
    keys = PublicKeys(run=fake_keygen(calls))
    path = ssh_dir(tmp_path, "diag_ssh_key") / "diag_ssh_key"
    assert keys.get(path) == READ_PUB
    assert keys.get(path) == READ_PUB
    assert calls == ["diag_ssh_key"]


def test_public_key_of_a_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        PublicKeys(run=fake_keygen([])).get(tmp_path / "nope")


def test_public_key_refuses_output_that_is_not_a_public_key(tmp_path):
    path = ssh_dir(tmp_path, "diag_ssh_key") / "diag_ssh_key"
    with pytest.raises(KeyUnavailable):
        PublicKeys(run=lambda p: "-----BEGIN OPENSSH PRIVATE KEY-----\n").get(path)


# --- injected vars -------------------------------------------------------------------


def test_runner_vars_carry_management_address_keys_and_ib_diag_source(tmp_path):
    keys = PublicKeys(run=fake_keygen([]))
    found = bundle.runner_vars(("10.0.0.5", "10.0.1.5"), ssh_dir(tmp_path, "diag_ssh_key", "ansible_ssh_key"), keys.get)
    assert found == {
        "ib_management_address": "10.0.0.5",
        "ib_diag_pubkey": READ_PUB,
        "ib_ansible_pubkey": WRITE_PUB,
        "ib_diag_source": "{{ playbook_dir }}/managed/ib_diag.py",
    }


def test_runner_vars_omit_a_key_whose_file_is_missing_and_an_unset_address(tmp_path):
    keys = PublicKeys(run=fake_keygen([]))
    found = bundle.runner_vars((), ssh_dir(tmp_path, "ansible_ssh_key"), keys.get)
    assert found == {"ib_ansible_pubkey": WRITE_PUB, "ib_diag_source": "{{ playbook_dir }}/managed/ib_diag.py"}


def test_render_inventory_without_runner_vars_is_unchanged():
    inv = inventory()
    text = bundle.render_inventory([inv.get("media")], inv, Path("/run/secrets"), "agent")
    expected = {
        "all": {
            "children": {"vms": {"hosts": {"media": {}}}},
            "hosts": {
                "media": {
                    "ansible_host": "10.0.0.20",
                    "ansible_ssh_common_args": "-F /dev/null -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes "
                    "-o UserKnownHostsFile=/run/secrets/known_hosts",
                    "ansible_ssh_private_key_file": "/run/secrets/ansible_ssh_key",
                    "ansible_user": "agent",
                }
            },
        }
    }
    assert text == json.dumps(expected, indent=1, sort_keys=True)


def test_render_inventory_adds_runner_vars_kind_and_vmid_per_target():
    inv = inventory()
    common = {"ib_management_address": "10.0.0.5", "ib_diag_source": "{{ playbook_dir }}/managed/ib_diag.py"}
    hosts = json.loads(bundle.render_inventory(inv.all(), inv, Path("/run/secrets"), "agent", common))["all"]["hosts"]
    assert {k: v for k, v in hosts["media"].items() if k.startswith("ib_")} == {**common, "ib_kind": "vm", "ib_vmid": 110}
    assert {k: v for k, v in hosts["pve"].items() if k.startswith("ib_")} == {**common, "ib_kind": "host"}
    assert hosts["pve"]["ansible_user"] == "agent"


# --- bundle ----------------------------------------------------------------------------


def build(tmp_path, name="b", **kw):
    args = dict(playbook="- hosts: media\n", files={}, roles_dir=None, inventory_text="{}", secrets_text="", meta={})
    args.update(kw)
    return bundle.build(tmp_path / name, **args)


def test_bundle_holds_iac_and_managed_roles_and_the_runner_ib_diag(tmp_path):
    iac, managed = tmp_path / "iac", tmp_path / "managed"
    role(iac, "vaultwarden")
    role(managed, "baseline")
    build(tmp_path, roles_dir=iac, managed_roles_dir=managed)
    assert sorted(p.name for p in (tmp_path / "b" / "roles").iterdir()) == ["baseline", "vaultwarden"]
    shipped = (tmp_path / "b" / "managed" / "ib_diag.py").read_bytes()
    assert shipped == Path(ib_diag_module.__file__).read_bytes()


def test_a_role_in_both_places_is_refused_not_overridden(tmp_path):
    iac, managed = tmp_path / "iac", tmp_path / "managed"
    role(iac, "baseline")
    role(managed, "baseline")
    with pytest.raises(bundle.BundleError, match="baseline"):
        build(tmp_path, roles_dir=iac, managed_roles_dir=managed)
    assert not (tmp_path / "b").exists()


def test_plan_files_cannot_land_in_the_runner_managed_directory(tmp_path):
    with pytest.raises(bundle.BundleError, match="managed/"):
        build(tmp_path, files={"managed/ib_diag.py": "evil"}, managed_roles_dir=tmp_path / "none")


def test_bundle_without_managed_roles_has_no_managed_directory(tmp_path):
    build(tmp_path)
    assert not (tmp_path / "b" / "managed").exists()


def test_managed_role_content_is_covered_by_the_hash(tmp_path):
    managed = tmp_path / "managed"
    role(managed, "baseline")
    first = build(tmp_path, "one", managed_roles_dir=managed)
    (managed / "baseline" / "tasks" / "main.yml").write_text("- name: y\n  ansible.builtin.debug: {}\n")
    assert build(tmp_path, "two", managed_roles_dir=managed) != first


# --- service -----------------------------------------------------------------------------


class FakeRunner:
    def run(self, root, check):
        return 0, json.dumps({"plays": [], "stats": {}})


class FakeSecrets:
    def ensure(self, refs):
        return "", []


def service(tmp_path, managed):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    keys = ssh_dir(tmp_path, "diag_ssh_key", "ansible_ssh_key")
    return PlanService(
        data_dir=tmp_path / "runner",
        inventory=inventory,
        runner=FakeRunner(),
        secrets=FakeSecrets(),
        notes=NoteWriter(vault),
        roles_dir=tmp_path / "iac",
        managed_roles_dir=managed,
        ssh_dir=keys,
        protected_addresses=("10.0.0.5",),
        write_user="agent",
        public_key=PublicKeys(run=fake_keygen([])).get,
        parse_yaml=json.loads,
        background=False,
    )


PLAYBOOK = json.dumps([{"hosts": "media", "roles": ["baseline"]}])


def test_service_injects_runner_vars_when_managed_roles_are_configured(tmp_path):
    role(tmp_path / "managed", "baseline")
    plan = service(tmp_path, tmp_path / "managed").propose(PlanInput(title="t", playbook=PLAYBOOK))
    root = tmp_path / "runner" / "plans" / plan["id"] / "bundle"
    media = json.loads((root / "inventory.yml").read_text())["all"]["hosts"]["media"]
    assert media["ib_management_address"] == "10.0.0.5"
    assert media["ib_diag_pubkey"] == READ_PUB and media["ib_ansible_pubkey"] == WRITE_PUB
    assert (root / "roles" / "baseline").is_dir() and (root / "managed" / "ib_diag.py").is_file()


def test_service_rejects_a_plan_when_a_role_name_collides(tmp_path):
    role(tmp_path / "managed", "baseline")
    role(tmp_path / "iac", "baseline")
    with pytest.raises(PlanRejected, match="baseline"):
        service(tmp_path, tmp_path / "managed").propose(PlanInput(title="t", playbook=PLAYBOOK))


def test_service_without_managed_roles_renders_the_old_inventory(tmp_path):
    plans = service(tmp_path, None)
    role(tmp_path / "iac", "baseline")
    plan = plans.propose(PlanInput(title="t", playbook=PLAYBOOK))
    text = (tmp_path / "runner" / "plans" / plan["id"] / "bundle" / "inventory.yml").read_text()
    assert "ib_" not in text and "10.0.0.5" not in text
