"""Structural checks of the bootstrap: the fences that make `diag` read-only and both keys
usable only from the management VM. ansible-playbook is not needed to run them."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2] / "ansible"
ROLE = ROOT / "roles" / "ib_access"
BASELINE = ROOT / "roles" / "baseline"


def _tasks(role=ROLE):
    return {t["name"]: t for t in yaml.safe_load((role / "tasks" / "main.yml").read_text())}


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
    assert "Match User diag,ansible,agent Address *,!{{ ib_management_address }}" in conf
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


# --- ib_identity: agent ----------------------------------------------------------------


def test_identity_defaults_keep_the_split_users():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["ib_identity"] == "split" and defaults["ib_remove_legacy"] is False


def test_split_tasks_do_not_run_in_agent_mode():
    tasks = _tasks()
    for name in (
        "Create the diag and ansible users",
        "diag key - forced command, management address only, no pty or forwarding",
        "ansible key - management address only",
        "sudo rules",
    ):
        assert tasks[name]["when"] == "ib_identity == 'split'"
    assert "when" not in tasks["Install the ib-diag dispatcher"]


def test_agent_has_exactly_two_keys_read_forced_to_ib_diag():
    keys = (ROLE / "templates" / "agent-authorized_keys.j2").read_text().splitlines()
    assert keys == [
        'restrict,from="{{ ib_management_address }}",command="/usr/bin/sudo -n /usr/local/sbin/ib-diag" {{ ib_diag_pubkey }}',
        'from="{{ ib_management_address }}",no-agent-forwarding,no-X11-forwarding {{ ib_ansible_pubkey }}',
    ]
    task = _tasks()["agent keys - read key forced to ib-diag, write key, both from the management address only"]
    assert task["ansible.builtin.template"]["mode"] == "0600"
    assert _tasks()["agent .ssh directory"]["ansible.builtin.file"]["mode"] == "0700"
    assert _tasks()["Create the agent user (no password, keys only)"]["ansible.builtin.user"]["password"] == "!"


def test_agent_sudo_rule_keeps_the_forced_request_and_is_validated():
    rule = (ROLE / "templates" / "ib-agent.j2").read_text()
    assert 'Defaults:agent !requiretty, env_keep += "SSH_ORIGINAL_COMMAND"' in rule
    assert "agent ALL=(ALL:ALL) NOPASSWD: ALL" in rule
    task = _tasks()["agent sudo rule"]["ansible.builtin.template"]
    assert task["dest"] == "/etc/sudoers.d/ib-agent" and task["validate"] == "/usr/sbin/visudo -cf %s"


def test_legacy_removal_is_guarded_and_removes_users_and_sudo_rules():
    tasks = _tasks()
    guard = tasks["Refuse to remove the legacy users unless agent is set up and in use"]
    assert "ib_identity == 'agent'" in guard["ansible.builtin.assert"]["that"]
    assert any("'diag', 'ansible'" in c for c in guard["ansible.builtin.assert"]["that"])
    users = tasks["Remove the legacy diag and ansible users and their homes"]
    assert users["loop"] == ["diag", "ansible"] and users["ansible.builtin.user"]["remove"] is True
    assert tasks["Remove the legacy sudo rules"]["loop"] == ["ib-diag", "ib-ansible"]


# --- baseline ----------------------------------------------------------------------------


def test_baseline_refuses_empty_admin_keys_and_root_connections():
    tasks = _tasks(BASELINE)
    assert "baseline_admin_keys | length > 0" in tasks["Check the baseline options"]["ansible.builtin.assert"]["that"]
    guard = tasks["Never turn root SSH off while the runner connects as root"]["ansible.builtin.assert"]
    assert "(ansible_user | default('')) != 'root'" in guard["that"]
    assert "agent" in guard["fail_msg"]
    names = list(tasks)
    assert names.index("Never turn root SSH off while the runner connects as root") < names.index("sshd - no root login, keys only")


def test_baseline_sshd_drop_in_and_effective_check():
    conf = (BASELINE / "templates" / "05-baseline.conf.j2").read_text()
    for line in ("PermitRootLogin no", "PasswordAuthentication no", "KbdInteractiveAuthentication no"):
        assert line in conf.splitlines()
    tasks = _tasks(BASELINE)
    drop_in = tasks["sshd - no root login, keys only"]["ansible.builtin.template"]
    assert drop_in["dest"] == "/etc/ssh/sshd_config.d/05-baseline.conf" and drop_in["validate"].startswith("/usr/sbin/sshd -t")
    effective = tasks["Root login and password login must really be off"]["ansible.builtin.assert"]["that"]
    assert "'permitrootlogin no' in baseline_sshd.stdout_lines" in effective
    assert "'passwordauthentication no' in baseline_sshd.stdout_lines" in effective


def test_baseline_defaults():
    defaults = yaml.safe_load((BASELINE / "defaults" / "main.yml").read_text())
    assert defaults["baseline_admin_user"] == "diego" and defaults["baseline_admin_keys"] == []
    assert defaults["baseline_admin_nopasswd"] is True and defaults["baseline_timezone"] == "Etc/UTC"
    assert "ib_kind" in defaults["baseline_guest_agent"]


def test_baseline_admin_can_never_be_root_or_a_runner_user():
    checks = _tasks(BASELINE)["Check the baseline options"]["ansible.builtin.assert"]["that"]
    assert any("'agent'" in c and "'ansible'" in c and "'diag'" in c and "'root'" in c for c in checks)
