"""Structural checks of the bootstrap: the fences that make `diag` read-only and both keys
usable only from the management VM. ansible-playbook is not needed to run them."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2] / "ansible"
ROLE = ROOT / "roles" / "ib_access"


def _tasks():
    return {t["name"]: t for t in yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())}


def test_diag_key_is_bound_to_the_forced_command_and_management_address():
    task = _tasks()["diag key - forced command, management address only, no pty or forwarding"]
    options = task["ansible.posix.authorized_key"]["key_options"]
    assert options.startswith("restrict,")
    assert 'from="{{ ib_management_address }}"' in options
    assert 'command="/usr/bin/sudo -n /usr/local/sbin/ib-diag"' in options
    assert task["ansible.posix.authorized_key"]["exclusive"] is True


def test_ansible_key_only_works_from_the_management_address():
    options = _tasks()["ansible key - management address only"]["ansible.posix.authorized_key"]["key_options"]
    assert 'from="{{ ib_management_address }}"' in options


def test_diag_sudo_allows_only_ib_diag_without_arguments():
    rule = (ROLE / "templates" / "ib-diag.j2").read_text()
    grants = [line for line in rule.splitlines() if line.startswith("diag ")]
    assert grants == ['diag ALL=(root) NOPASSWD: /usr/local/sbin/ib-diag ""']
    assert 'env_keep += "SSH_ORIGINAL_COMMAND"' in rule


def test_diag_is_never_in_the_docker_group():
    task = _tasks()["diag must not be in the docker group (docker group means root)"]
    assert "docker" in task["failed_when"]


def test_sshd_refuses_runner_users_from_other_addresses():
    conf = (ROLE / "templates" / "sshd-infra-brain.conf.j2").read_text()
    assert "Match User diag,ansible Address *,!{{ ib_management_address }}" in conf
    assert "PubkeyAuthentication no" in conf


def test_bootstrap_skips_lxcs_and_refuses_the_management_vm():
    plays = yaml.safe_load((ROOT / "bootstrap.yml").read_text())
    assert plays[0]["hosts"] == "all:!lxcs"
    checks = plays[0]["pre_tasks"][0]["ansible.builtin.assert"]["that"]
    assert "ansible_host != ib_management_address" in checks


def test_dispatcher_installed_is_the_one_the_runner_validates_with():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["ib_diag_source"].endswith("runner/app/catalog/ib_diag.py")


def test_ib_diag_can_be_updated_alone_without_skipping_the_target_guard():
    assert "ib_diag" in _tasks()["Install the ib-diag dispatcher"]["tags"]
    play = yaml.safe_load((ROOT / "bootstrap.yml").read_text())[0]
    assert "always" in play["pre_tasks"][0]["tags"]
