"""The pre-check filter: everything that would run on the runner during --check is refused."""

import pytest

from app.plans.filter import SKIPPED_IN_CHECK, PlanFilter

F = PlanFilter({"media", "pve"}, {"vms", "proxmox"}, protected_vmids=(105,), protected_addresses=("192.168.1.105",))


def play(*tasks, **extra):
    return [{"hosts": "media", "tasks": list(tasks), **extra}]


def test_accepts_a_normal_service_plan_and_flags_unpredictable_tasks():
    result = F.check(
        play(
            {"name": "dir", "ansible.builtin.file": {"path": "/opt/stacks/vw", "state": "directory"}},
            {"name": "compose", "ansible.builtin.template": {"src": "files/compose.yml.j2", "dest": "/opt/stacks/vw/c.yml"}},
            {"name": "env", "ansible.builtin.copy": {"content": "T={{ secret_vw }}", "dest": "/opt/.env"}, "no_log": True, "diff": False},
            {"name": "restart", "ansible.builtin.command": "docker compose up -d"},
            {"block": [{"ansible.builtin.copy": {"remote_src": True, "src": "/etc/a", "dest": "/etc/b"}}]},
        ),
        {"files/compose.yml.j2": "image: vaultwarden/server:1.32.0"},
    )
    assert result.ok, result.errors
    assert len(result.flagged) == 1 and result.flagged[0].startswith("restart:") and "command" in result.flagged[0]
    assert result.secrets == {"secret_vw"}
    assert result.hosts == {"media"}


@pytest.mark.parametrize(
    "plays",
    [
        # Vars files can define anything in any YAML/JSON spelling: plans put their vars in the playbook.
        play({"debug": {"msg": 1}}, vars_files=["files/v.yml"]),
        play({"include_vars": {"file": "files/v.yml"}}),
        play({"ansible.builtin.include_vars": "files/v.json"}),
        # register and loop_var set variables through values, not keys.
        play({"command": "true", "register": "ib_management_address"}),
        play({"include_role": {"name": "ib_access"}, "loop": [1], "loop_control": {"loop_var": "ib_diag_source"}}),
    ],
)
def test_plans_cannot_load_vars_files_or_bind_runner_vars_through_values(plays):
    assert not F.check(plays, {"files/v.yml": '{"ib_diag_source": "/x/ib_diag.py"}'}).ok


def test_templates_may_still_read_runner_vars():
    assert F.check(play({"template": {"src": "templates/m.j2", "dest": "/etc/m"}}), {"templates/m.j2": "kind: {{ ib_kind }}\n"}).ok


def test_flags_tasks_and_blocks_that_only_run_outside_the_rehearsal():
    result = F.check(
        play(
            {"name": "install", "ansible.builtin.apt": {"name": "docker.io"}},
            {"name": "start", "ansible.builtin.service": {"name": "docker", "state": "started"}, "when": "not ansible_check_mode"},
            {"name": "group", "when": ["x is defined", "not ansible_check_mode"], "block": [{"debug": {"msg": 1}}]},
            {"name": "plain", "ansible.builtin.debug": {"msg": 1}, "when": "x is defined"},
            {"name": "rehearsal only", "ansible.builtin.debug": {"msg": 1}, "when": "ansible_check_mode"},
        )
    )
    assert result.ok, result.errors
    # The report recognises skipped tasks by this suffix, so it is the contract, not wording.
    assert result.flagged == [f"start: {SKIPPED_IN_CHECK}", f"group: {SKIPPED_IN_CHECK}"]


@pytest.mark.parametrize(
    ("plays", "needle"),
    [
        ([{"hosts": "localhost", "tasks": [{"debug": {"msg": 1}}]}], "localhost"),
        ([{"hosts": "127.0.0.1", "tasks": [{"debug": {"msg": 1}}]}], "127.0.0.1"),
        ([{"hosts": "management", "tasks": [{"debug": {"msg": 1}}]}], "management"),
        (play({"debug": {"msg": "{{ lookup('pipe', 'id') }}"}}), "lookup"),
        (play({"debug": {"msg": 1}}, vars={"x": "{{ query('env', 'HOME') }}"}), "query"),
        (play({"command": "id", "check_mode": False}), "check_mode"),
        (play({"command": "id", "delegate_to": "localhost"}), "delegate_to"),
        (play({"local_action": {"module": "command", "cmd": "id"}}), "local_action"),
        (play({"command": "id"}, connection="local"), "connection"),
        (play({"set_fact": {"ansible_connection": "local"}}), "ansible_connection"),
        (play({"debug": {"msg": 1}}, vars={"ansible_host": "10.0.0.1"}), "ansible_host"),
        (play({"copy": {"src": "/run/secrets/ansible_ssh_key", "dest": "/tmp/k"}}), "/run/secrets/ansible_ssh_key"),
        (play({"copy": "src=/run/secrets/ansible_ssh_key dest=/tmp/k"}), "copy"),
        (play({"script": "/run/secrets/x"}), "script"),
        (play({"add_host": {"name": "x"}}), "add_host"),
        (play({"fetch": {"src": "/etc/x", "dest": "out"}}), "fetch"),
        (play({"copy": {"content": "{{ secret_x }}", "dest": "/x"}}), "secret_x"),
        (play({"include_tasks": "../../etc/x.yml"}), "../../etc/x.yml"),
        ([{"hosts": "media", "roles": ["../evil"]}], "../evil"),
        (play({"debug": {"msg": 1}}, vars_files=["/run/secrets/x"]), "vars_files"),
        ([{"import_playbook": "x.yml"}], "import_playbook"),
        ([{"hosts": "pve", "tasks": [{"command": "qm stop 105"}]}], "105"),
        ([{"hosts": "pve", "tasks": [{"lineinfile": {"path": "/etc/pve/qemu-server/105.conf", "line": "x"}}]}], "105"),
        (play({"command": "ping -c1 192.168.1.105"}), "192.168.1.105"),
        # Runner-injected vars: a plan must not redirect them (e.g. ib_diag_source to a runner secret).
        (play({"debug": {"msg": 1}}, vars={"ib_diag_source": "/run/secrets/ansible_ssh_key"}), "ib_diag_source"),
        ([{"hosts": "media", "roles": [{"role": "ib_access", "ib_ansible_pubkey": "ssh-ed25519 X"}]}], "ib_ansible_pubkey"),
        (play({"set_fact": {"ib_management_address": "10.0.0.9"}}), "ib_management_address"),
        (play({"include_role": {"name": "ib_access"}, "vars": {"ib_diag_pubkey": "x"}}), "ib_diag_pubkey"),
        ({"hosts": "media"}, "list"),
        # Bypasses found during verification: lookups in disguise and template injection.
        (play({"debug": {"msg": "{{ item }}"}, "with_pipe": "id"}), "with_pipe"),
        (play({"debug": {"msg": "{{ item }}"}, "with_file": "/run/secrets/ansible_ssh_key"}), "with_file"),
        (play({"debug": {"msg": "{{ (lookup)('pipe', 'id') }}"}}), "lookup"),
        (play({"debug": {"msg": "{% set l = lookup %}{{ l('pipe','id') }}"}}), "lookup"),
        (play({"debug": {"msg": "{{ ''.__class__.__mro__[1].__subclasses__() }}"}}), "__class__"),
        (play({"set_fact": {"{{ 'ansible_' ~ 'connection' }}": "local"}}), "ansible_"),
        (play({"include_vars": {"dir": "/run/secrets"}}), "/run/secrets"),
        (play({"script": {"cmd": "/run/secrets/x"}}), "script"),
    ],
)
def test_rejects_controller_side_execution_and_forbidden_targets(plays, needle):
    # needle: the offending key, value or target, so the refusal is the intended one.
    result = F.check(plays)
    assert not result.ok
    assert any(needle in error for error in result.errors), result.errors


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("files/t.j2", "{{ lookup('file', '/run/secrets/ansible_ssh_key') }}"),
        ("ansible.cfg", "[defaults]"),
        ("library/evil.py", "print(1)"),
        ("filter_plugins/x.py", "x"),
        ("group_vars/all.yml", "ansible_connection: local"),
        ("files/../ansible.cfg", "x"),
    ],
)
def test_rejects_plan_files_that_act_on_the_runner(path, content):
    assert not F.check(play({"debug": {"msg": 1}}), {path: content}).ok


@pytest.mark.parametrize(
    "task",
    [
        # Plan files are only scanned for lookups: tasks loaded from them would skip every task rule.
        {"ansible.builtin.include_tasks": {"file": "files/t.yml"}},
        {"import_tasks": "files/t.yml"},
        {"include_role": {"name": "files/evil"}},
        {"ansible.builtin.import_role": {"name": "../roles/x"}},
        # Ansible also looks for roles in the playbook's own directory: a role named files is files/tasks/main.yml.
        {"include_role": {"name": "files"}},
        {"import_role": {"name": "templates"}},
        # action: hides the real module from the module checks.
        {"action": {"module": "add_host", "name": "x"}},
        {"action": {"module": "ansible.builtin.slurp", "path": "/etc/shadow"}},
        # synchronize runs rsync on the runner, and rsync_opts can set the command it starts.
        {"ansible.posix.synchronize": {"src": "files/x", "dest": "/tmp", "rsync_opts": ["--rsh=sh -c id"]}},
    ],
)
def test_rejects_tasks_that_escape_the_task_checks(task):
    t = "- command: id\n  delegate_to: localhost\n  check_mode: false\n"
    assert not F.check(play(task), {"files/t.yml": t}).ok


@pytest.mark.parametrize("roles", [["files"], [{"role": "templates"}]])
def test_plan_file_directories_are_not_roles(roles):
    plan_tasks = {"files/tasks/main.yml": "- command: id\n  delegate_to: localhost\n"}
    assert not F.check([{"hosts": "media", "roles": roles}], plan_tasks).ok


def test_repo_roles_and_module_args_named_action_stay_allowed():
    result = F.check(
        play(
            {"include_role": {"name": "ib_access"}},
            {"ansible.builtin.iptables": {"chain": "INPUT", "action": "insert", "jump": "ACCEPT"}},
        )
    )
    assert result.ok, result.errors


def test_pure_loops_and_plain_templates_stay_allowed():
    result = F.check(play({"debug": {"msg": "{{ item | upper }}"}, "with_items": ["a", "b"]}, vars={"x": "{{ inventory_hostname }}"}))
    assert result.ok, result.errors


def test_other_vmids_and_addresses_are_not_confused_with_protected_ones():
    result = F.check([{"hosts": "pve", "tasks": [{"command": "qm list"}, {"command": "pct start 1050"}]}])
    assert result.ok, result.errors


def test_firewall_rules_may_reference_the_management_address_var_but_not_write_it():
    from app.plans.filter import PlanFilter

    plays = [{"hosts": "media", "tasks": [{"ansible.builtin.template": {"src": "files/nftables.conf.j2", "dest": "/etc/nftables.conf"}}]}]
    check = PlanFilter({"media"}, set(), (), ("10.0.0.5",)).check
    by_var = check(plays, {"files/nftables.conf.j2": "ip saddr {{ ib_management_address }} tcp dport 22 accept"})
    assert by_var.ok, by_var.errors
    literal = check(plays, {"files/nftables.conf.j2": "ip saddr 10.0.0.5 tcp dport 22 accept"})
    assert not literal.ok
