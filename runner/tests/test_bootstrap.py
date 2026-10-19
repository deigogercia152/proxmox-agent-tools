"""Structural checks of the bootstrap: the fences that make `diag` read-only and both keys
usable only from the management VM. ansible-playbook is not needed to run them.

Tasks are found by what they do (module and arguments), never by their display name, so
renaming or reordering unrelated tasks does not break these tests."""

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "ansible"
ROLE = ROOT / "roles" / "ib_access"
BASELINE = ROOT / "roles" / "baseline"
FROM_MANAGEMENT = 'from="{{ ib_management_address }}"'
FORCED_IB_DIAG = 'command="/usr/bin/sudo -n /usr/local/sbin/ib-diag"'


def _load(path):
    return yaml.safe_load(path.read_text())


def _tasks(role=ROLE):
    return _load(role / "tasks" / "main.yml")


def _find(tasks, module, **args):
    """The one task using `module` whose arguments include `args`."""
    found = [t for t in tasks if isinstance(t.get(module), dict) and all(t[module].get(k) == v for k, v in args.items())]
    assert len(found) == 1, f"{module} {args}: {len(found)} tasks"
    return found[0]


def _asserts(tasks):
    return [t for t in tasks if "ansible.builtin.assert" in t]


def _assert_with(tasks, condition):
    """The one assert task that checks `condition` (exact expression)."""
    found = [t for t in _asserts(tasks) if condition in t["ansible.builtin.assert"]["that"]]
    assert len(found) == 1, condition
    return found[0]


def _options(key_line):
    """The comma-separated options of an authorized_keys line, before its key placeholder."""
    return key_line.rsplit(" {{ ", 1)[0].split(",")


def _key_lines(template):
    return [line for line in (ROLE / "templates" / template).read_text().splitlines() if line and not line.startswith("#")]


# --- ib_identity: split -------------------------------------------------------------------


def test_diag_key_is_restricted_forced_to_ib_diag_and_only_from_the_management_address():
    module = _find(_tasks(), "ansible.posix.authorized_key", user="diag")["ansible.posix.authorized_key"]
    options = module["key_options"].split(",")
    assert "restrict" in options and FROM_MANAGEMENT in options and FORCED_IB_DIAG in options
    assert module["exclusive"] is True


def test_ansible_key_only_works_from_the_management_address():
    module = _find(_tasks(), "ansible.posix.authorized_key", user="ansible")["ansible.posix.authorized_key"]
    assert FROM_MANAGEMENT in module["key_options"].split(",")


def test_diag_sudo_allows_only_ib_diag_without_arguments():
    rule = (ROLE / "templates" / "ib-diag.j2").read_text()
    grants = [line for line in rule.splitlines() if line.startswith("diag ")]
    assert grants == ['diag ALL=(root) NOPASSWD: /usr/local/sbin/ib-diag ""']
    assert 'env_keep += "SSH_ORIGINAL_COMMAND"' in rule


def test_diag_in_the_docker_group_fails_the_bootstrap():
    checks = [t for t in _tasks() if "docker" in str(t.get("failed_when", "")) and "diag" in str(t.get("ansible.builtin.command"))]
    assert len(checks) == 1


def test_sshd_refuses_runner_users_from_other_addresses():
    conf = (ROLE / "templates" / "sshd-infra-brain.conf.j2").read_text().splitlines()
    [match] = [line for line in conf if line.startswith("Match ")]
    words = match.split()
    assert set(words[words.index("User") + 1].split(",")) == {"diag", "ansible", "agent"}
    assert "Address *,!{{ ib_management_address }}" in match
    assert "PubkeyAuthentication no" in [line.strip() for line in conf]


def test_bootstrap_skips_lxcs_and_refuses_the_management_vm():
    play = _load(ROOT / "bootstrap.yml")[0]
    assert play["hosts"] == "all:!lxcs"
    _assert_with(play["pre_tasks"], "ansible_host != ib_management_address")


def test_dispatcher_installed_is_the_one_the_runner_validates_with():
    source = _load(ROLE / "defaults" / "main.yml")["ib_diag_source"].replace("{{ playbook_dir }}", str(ROOT))
    assert Path(source).resolve() == (REPO / "runner" / "app" / "catalog" / "ib_diag.py").resolve()
    _find(_tasks(), "ansible.builtin.copy", src="{{ ib_diag_source }}", dest="/usr/local/sbin/ib-diag")


def test_ib_diag_can_be_updated_alone_without_skipping_the_target_guard():
    install = _find(_tasks(), "ansible.builtin.copy", dest="/usr/local/sbin/ib-diag")
    assert "ib_diag" in install["tags"]
    guard = _assert_with(_load(ROOT / "bootstrap.yml")[0]["pre_tasks"], "ansible_host != ib_management_address")
    assert "always" in guard["tags"]


# --- ib_identity: agent ----------------------------------------------------------------


def test_identity_defaults_keep_the_split_users_and_never_remove_them():
    defaults = _load(ROLE / "defaults" / "main.yml")
    assert defaults["ib_identity"] == "split" and defaults["ib_remove_legacy"] is False


def test_split_user_tasks_do_not_run_in_agent_mode_but_the_dispatcher_always_installs():
    tasks = _tasks()
    creates_users = [t for t in tasks if t.get("loop") == ["diag", "ansible"] and "ansible.builtin.user" in t]
    split_only = [
        *(t for t in tasks if t.get("ansible.posix.authorized_key", {}).get("user") in ("diag", "ansible")),
        *(t for t in creates_users if t["ansible.builtin.user"].get("state") != "absent"),
        *(t for t in tasks if t.get("loop") == ["ib-diag", "ib-ansible"] and "ansible.builtin.template" in t),
    ]
    assert len(split_only) == 4
    assert all(t["when"] == "ib_identity == 'split'" for t in split_only)
    assert "when" not in _find(tasks, "ansible.builtin.copy", dest="/usr/local/sbin/ib-diag")


def test_agent_read_key_is_forced_to_ib_diag_and_both_keys_only_work_from_the_management_address():
    lines = _key_lines("agent-authorized_keys.j2")
    assert len(lines) == 2
    [read] = [line for line in lines if line.endswith("{{ ib_diag_pubkey }}")]
    [write] = [line for line in lines if line.endswith("{{ ib_ansible_pubkey }}")]
    read_options = _options(read)
    assert "restrict" in read_options and FROM_MANAGEMENT in read_options and FORCED_IB_DIAG in read_options
    assert FROM_MANAGEMENT in _options(write)


def test_agent_account_has_no_password_and_private_ssh_files():
    tasks = _tasks()
    assert _find(tasks, "ansible.builtin.user", name="agent")["ansible.builtin.user"]["password"] == "!"
    assert _find(tasks, "ansible.builtin.template", src="agent-authorized_keys.j2")["ansible.builtin.template"]["mode"] == "0600"
    ssh_dir = [t for t in tasks if str(t.get("ansible.builtin.file", {}).get("path", "")).endswith("/.ssh")]
    assert [t["ansible.builtin.file"]["mode"] for t in ssh_dir] == ["0700"]


def test_agent_sudo_rule_keeps_the_forced_request_and_is_validated():
    rule = (ROLE / "templates" / "ib-agent.j2").read_text()
    assert 'env_keep += "SSH_ORIGINAL_COMMAND"' in rule
    assert "agent ALL=(ALL:ALL) NOPASSWD: ALL" in rule
    task = _find(_tasks(), "ansible.builtin.template", src="ib-agent.j2")["ansible.builtin.template"]
    assert task["dest"] == "/etc/sudoers.d/ib-agent" and task["validate"].startswith("/usr/sbin/visudo -c")


def test_legacy_removal_is_guarded_and_removes_users_and_sudo_rules():
    tasks = _tasks()
    guard = _assert_with(tasks, "ib_identity == 'agent'")["ansible.builtin.assert"]["that"]
    assert any("'diag', 'ansible'" in c for c in guard)
    removals = [t for t in tasks if t.get("when") == "ib_remove_legacy | bool"]
    users = [t for t in removals if t.get("ansible.builtin.user", {}).get("remove") is True]
    assert [t["loop"] for t in users] == [["diag", "ansible"]]
    rules = [t for t in removals if t.get("ansible.builtin.file", {}).get("state") == "absent"]
    assert [t["loop"] for t in rules] == [["ib-diag", "ib-ansible"]]
    assert tasks.index(_assert_with(tasks, "ib_identity == 'agent'")) < tasks.index(users[0])


# --- baseline ----------------------------------------------------------------------------


def test_baseline_refuses_to_run_without_admin_keys():
    assert _load(BASELINE / "defaults" / "main.yml")["baseline_admin_keys"] == []
    _assert_with(_tasks(BASELINE), "baseline_admin_keys | length > 0")


def test_baseline_refuses_root_connections_before_turning_root_ssh_off():
    tasks = _tasks(BASELINE)
    guard = _assert_with(tasks, "(ansible_user | default('')) != 'root'")
    sshd = _find(tasks, "ansible.builtin.template", dest="/etc/ssh/sshd_config.d/05-baseline.conf")
    assert tasks.index(guard) < tasks.index(sshd)


def test_baseline_sshd_drop_in_turns_root_and_password_login_off_and_checks_it_took_effect():
    conf = (BASELINE / "templates" / "05-baseline.conf.j2").read_text().splitlines()
    for line in ("PermitRootLogin no", "PasswordAuthentication no", "KbdInteractiveAuthentication no"):
        assert line in conf
    drop_in = _find(_tasks(BASELINE), "ansible.builtin.template", dest="/etc/ssh/sshd_config.d/05-baseline.conf")
    assert drop_in["ansible.builtin.template"]["validate"].startswith("/usr/sbin/sshd -t")
    effective = _assert_with(_tasks(BASELINE), "'permitrootlogin no' in baseline_sshd.stdout_lines")
    assert "'passwordauthentication no' in baseline_sshd.stdout_lines" in effective["ansible.builtin.assert"]["that"]


def test_baseline_installs_the_guest_agent_only_on_vms():
    guest_agent = _load(BASELINE / "defaults" / "main.yml")["baseline_guest_agent"]
    assert "ib_kind" in guest_agent and "'vm'" in guest_agent


def test_baseline_admin_can_never_be_root_or_a_runner_user():
    checks = [c for t in _asserts(_tasks(BASELINE)) for c in t["ansible.builtin.assert"]["that"]]
    assert any(all(f"'{user}'" in c for user in ("root", "agent", "ansible", "diag")) for c in checks)
