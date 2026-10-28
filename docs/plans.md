# Ansible plans

The model writes a playbook. The runner rehearses it, and you approve the **real** rehearsal output. Only then is the plan applied, exactly as rehearsed. The design is in [ADR 0001](adr/0001-ansible-runner.md).

## Flow

```
propose_plan ─▶ pre-check filter ─▶ frozen bundle (sha256) ─▶ ansible-playbook --check --diff
                     │ refused: errors back to the model, nothing ran
                     ▼
        full report rendered by the runner, attached to the reply as a source (you read it with scroll)
                     ▼
apply_plan(id) when you ask ─▶ short dialog: id, hash, targets, warnings ─▶ OK? ─▶ approve(hash)
                                                                          └▶ Cancel: rejected, model asks what to change
approve ─▶ hash + bytes on disk verified ─▶ snapshots ─▶ apply (stops at first failure)
        ─▶ health checks ─▶ documentation note ─▶ commit in iac/plans/
```

| Step | Guarantee |
|------|-----------|
| Pre-check filter | Runs before Ansible starts. It refuses anything that would run on the runner during `--check`; see the table below. |
| Bundle | The playbook, its `files/` and `templates/`, a copy of `iac/roles` and of the [managed roles](#managed-roles), a fixed `ansible.cfg`, encrypted secrets, and an inventory with **only** allowed targets and the runner's connection settings. Every byte is covered by the hash. |
| Report | Attached to the reply as a source, not as message text: it scrolls, and it is not sent back to the model on later turns. Shows the tier, targets, hash, changed tasks with diffs and the doc diff. Flagged separately: tasks check mode cannot predict (`shell`, `command`, `raw`, `script`), host-tier plans, and a failed rehearsal. |
| Dialog | Open WebUI's confirmation cannot scroll, so `apply_plan` shows a short summary: title, tier, targets, hash, the same warnings and the change count. Approve only if the id and hash match the report you read. |
| Approve | Accepted only for a `checked` plan, only with its exact hash, only if the bundle still hashes to it, and only while the rehearsal is younger than `PLAN_MAX_AGE_HOURS` (default 24; older plans are shown as *old plan* and must be proposed again). A superseded plan is refused with the id of the plan that replaced it. At most one plan runs per target: a plan on `media` does not wait for one on `guest-nw`, but a host-tier plan waits for every running plan and blocks them all. `GET /plans/active` lists the running plans and the targets they lock. |
| Timeouts and cancel | `ansible-playbook` runs in its own process group. `PLAN_APPLY_TIMEOUT_SECONDS` (default 3600) limits the whole run and `PLAN_TASK_TIMEOUT_SECONDS` (default 600, Ansible's `task_timeout`) each task; SSH uses `ServerAliveInterval=15`, `ServerAliveCountMax=4`, `ConnectTimeout=10` and `ControlPersist=30s`, so a session dropped by a firewall fails in about a minute. A timed-out run is killed with its ssh children and ends `failed` with `failure: timeout`; `cancel` (`POST /plans/<id>/cancel`, MCP `cancel_plan`) kills it and ends it `cancelled`. Either way the targets are free again without restarting the runner. Cancelling a rehearsed plan makes it unappliable. |
| Firewall warning | A plan whose playbook or files mention nftables, iptables, ufw or firewalld carries a warning in the report: loading firewall rules on the target Ansible is connected to can drop that SSH session. |
| Snapshots | Before apply, each VM/LXC target gets a Proxmox snapshot `ib-<plan id>` (disk only). Only the newest `SNAPSHOT_KEEP` (default 3) runner snapshots per guest are kept: older `ib-*` snapshots are deleted right after the new one, so an older plan may no longer roll back. Snapshots you take yourself are never touched. Guests whose storage cannot snapshot are listed in the dialog. The host has no snapshot: `/etc/network/interfaces`, `/etc/default/grub`, `/etc/kernel/cmdline`, `/etc/modules`, `/etc/fstab` and `/etc/hosts` are copied into the plan directory first. If a snapshot fails, nothing is applied. |
| Apply | `any_errors_fatal`: the first failure stops everything. Continuing needs a new plan. |
| Health checks | `health_checks` (`target`, `port`, `path`, `expect_status`, optional `host`) run through `http_check` after apply. `host` must be one of the target's own addresses; omit it for `127.0.0.1`. A failing check ends the plan as `applied_unhealthy`. |
| Rollback | `rollback_plan(id)` shows the snapshots in a dialog and, after OK, rolls the guests back. The host is never rolled back automatically: restore its backed-up files with a new plan. |
| Revisions | Each new version is a new bundle with a new hash and gets a new rehearsal. `revises=<id>` marks the old plan as superseded (it can no longer be applied). Instead of the whole playbook a revision can send `patch`, a unified diff over the playbook of `revises`; the previous plan's files are kept unless new `files` are given. A patch whose hunks do not match is refused. |
| Documentation note | `doc_mode`: `auto` (default: create, or replace the version seen at the rehearsal), `create` or `update` (refused at the rehearsal if the note exists or is missing), `append_section` (adds `doc_content` at the end of the note as it is at apply time, e.g. one Historial line). `doc_on_failure: true` writes it even when the apply fails, times out or is cancelled. |

## What the filter refuses

| Refused | Why |
|---------|-----|
| `hosts: localhost` / `127.0.0.1`, unknown targets, the management VM | It would run on the runner, or outside the allowed inventory. |
| `lookup()`, `query()`, `q()` anywhere (also aliased inside Jinja), `with_*` loops other than the pure ones (`with_items`, `with_dict`, …), templates included | Lookups run on the runner: `pipe` executes commands there, and `file`/`env` read its secrets. `with_pipe` and `with_file` are lookups too. |
| `__` inside a template, templated keys | Ansible templating is not a sandbox: dunder access reaches Python objects on the runner. A templated key can build `ansible_connection`. |
| `check_mode: false` | That task would run for real during the rehearsal. |
| `local_action`, `connection`, `delegate_to` the runner, `ansible_*` variables, `add_host`, `action:` (write the module as the task key), `synchronize` (runs rsync on the runner) | These switch execution to the runner or bypass the target check. |
| Absolute or `..` paths in `src`, `dir`, `include_*`, `vars_files`, `script` (string or `cmd`); `k=v` module strings; `fetch` | They would read or write files on the runner, for example copy `/run/secrets/ansible_ssh_key` to a target. |
| `include_tasks`, `import_tasks` and `include` at all; `roles:`, `include_role` or `import_role` with anything but a plain repo role name, and never `files` or `templates` (Ansible also finds roles in the playbook's directory) | Plan files are only scanned for lookups: tasks loaded from them would skip every check in this table. Put the tasks in the playbook. |
| Plan files outside `files/` and `templates/` | Ansible auto-loads `library/`, `*_plugins/`, `group_vars/` and `ansible.cfg` placed next to a playbook. |
| `secret_*` used without `no_log: true` and `diff: false` | The value would appear in the dialog and reach the model. |
| References to VMID 105 (`qm … 105`, `/105.conf`, `vm-105-…`) or the management address | Hard rule. This check is a heuristic: at host tier your review is the real fence (ADR R2). |
| Defining `ib_management_address`, `ib_diag_pubkey`, `ib_ansible_pubkey`, `ib_diag_source`, `ib_kind` or `ib_vmid` (play, role or task vars, `set_fact`, `register`, `loop_var`); `vars_files` and `include_vars` at all | The runner writes them for the managed roles. Play vars beat inventory vars, so a plan could point `ib_diag_source` at a runner secret and copy it to a target. |
| A host-tier plan without `phase: n/m` | Changes to the host always go in phases. |
| LXC targets while `ALLOW_PCT_REMOTE=false` | CVE-2026-16658 in `proxmox_pct_remote`. |

Everything else is allowed, and you review it in the dialog.

## Steps the rehearsal cannot run

In `--check`, Ansible reports what each task would change, but it changes nothing. A task that needs the result of an earlier one therefore fails in the rehearsal and would work on apply. For example: install `docker.io`, then start the `docker` service. The service does not exist yet, because the install did not happen.

Guard such tasks with `when: not ansible_check_mode`, never with `check_mode: false`, which the filter refuses:

```yaml
- name: Install Docker
  ansible.builtin.apt: {name: [docker.io, docker-compose], state: present}
- name: Start Docker
  ansible.builtin.service: {name: docker, state: started, enabled: true}
  when: not ansible_check_mode
```

A guarded task runs only on apply, so the rehearsal shows nothing about it. The report and the dialog list every such task under **Skipped during the rehearsal**, so you know which steps you approve without having seen them. Keep the guard to the tasks that need it, and add a `health_checks` entry for what they start.

### Probes: read-only commands that do run in the rehearsal

Mark a task `vars: {ib_probe: true}` (or tag `ib_probe`) and it runs for real in the rehearsal, so later tasks can use its output instead of `| default('')`. Only `ansible.builtin.command` (never `shell`, no `args`, no templating in the command) running one of these: `pct config|status|list`, `qm config|status`, `lxc-info`, `ip [-4|-6|-br|-o] addr|route|link [show|list] [dev IFACE]` (never add, del, flush or set), `systemctl is-active|is-enabled|status|show <units>` (no options), `getent passwd|group|hosts|ahosts*|services` (never `shadow`), `id`, `dpkg -l`, `apt-cache policy`, `findmnt`, `df`, `cat <path>` (same rules as `read_file`), `stat [-L] [-c FORMAT] <path>` and `ls <path>` (same trees as `file_owner`). A probe cannot set `environment`, `delegate_to`, `become_user` or `become_method`. Anything else marked as a probe refuses the plan with the reason. The runner adds `check_mode: false` and `changed_when: false` to those tasks in the bundle (a plan still cannot write `check_mode: false`) and keeps the playbook as written in `playbook.src.yml`; the report marks them `probe`.

## Secrets

Playbooks reference secrets by name, as `{{ secret_vaultwarden_admin_token }}`:

- The first time a name is used, the runner generates a random value.
- It encrypts it with `ansible-vault` into `iac/secrets/<name>.yml`.
- The model never sees the value.

To store a value you already have (for example an external API key), create that file yourself:

```bash
ansible-vault encrypt_string --vault-password-file secrets/vault_password \
  --name secret_<name> > iac/secrets/<name>.yml
```

Do not keep the runner's own secrets (vault password, SSH keys) in a service the runner manages, such as Vaultwarden.

## The IaC repo

`iac/` is a local git repo on the management VM. Open WebUI does not mount it.

| Path | Content |
|------|---------|
| `iac/inventory.yml` | The targets (see [bootstrap](bootstrap.md)). |
| `iac/roles/` | Your roles. They are copied into every bundle, so a later edit never changes an approved plan. |
| `iac/secrets/` | Encrypted secrets. |
| `iac/plans/<date>-<id>/` | Every applied plan, committed by the runner. |

## Managed roles

Both roles that touch sshd reload it with `systemctl try-reload-or-restart ssh.service`, which also works on guests that run sshd through `ssh.socket` (Debian 13 LXC).

The roles in this repo's `ansible/roles` ship with the runner (mounted read-only at `MANAGED_ROLES_DIR`, default `/app/managed-roles`) and are copied into every bundle next to `iac/roles`. A plan applies them by name:

| Role | What it does |
|------|--------------|
| `ib_access` | The runner's access on a target. `ib_identity: agent` adds the single `agent` user, and `ib_remove_legacy: true` removes `diag` and `ansible`. See [Identities](identities.md). |
| `ib_dns` | Fixed DNS servers on a DHCP guest (`ib_dns_servers`, required IPv4 list; optional `ib_dns_search`): dhclient keeps them at every renewal (`supersede`), `/etc/resolv.conf` uses them at once and, on an LXC, Proxmox stops rewriting it (`/etc/.pve-ignore.resolv.conf`). Guests whose DHCP client is not dhclient are refused with a message. |
| `baseline` | Every guest: the admin user (`baseline_admin_keys` is required), sudo, root SSH and password login off, the QEMU guest agent on VMs, unattended upgrades and the time zone. It refuses to run while the runner connects as root. |

The runner adds these host vars to the bundle inventory for every target, so plans never pass keys or addresses themselves. The bundle hash covers them, like every other byte.

| Var | Value |
|-----|-------|
| `ib_kind`, `ib_vmid` | From the inventory. `ib_vmid` is only set for VMs and LXCs. |
| `ib_management_address` | The first address in `MANAGEMENT_ADDRESSES`. Plans may reference it, e.g. in a firewall rule that lets the runner in (`ip saddr {{ ib_management_address }} tcp dport 22 accept`); writing the address itself is still refused. |
| `ib_diag_pubkey`, `ib_ansible_pubkey` | The public halves of the runner's read and write keys, from `ssh-keygen -y`. A var is left out when its key file is missing. |
| `ib_diag_source` | `{{ playbook_dir }}/managed/ib_diag.py`: the runner's own `ib-diag`, copied into the bundle. Plan files cannot be written under `managed/`. |

A role name that exists in both `iac/roles` and the managed roles is refused with an error. A managed role is never overridden silently: rename your role instead.
