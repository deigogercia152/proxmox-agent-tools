# ADR 0001: Writes go through an Ansible runner that executes approved plans

- Status: Proposed
- Date: 2026-10-14
- Supersedes: the "typed executor primitive per write action" model and the "never SSH" principle
- Amended by: [ADR 0002](0002-natural-language-management.md) (identities, LXC access, guest creation, roles)

## Decision

The AI stops executing actions and produces reviewable artifacts instead. A runner (the evolution of `executor/`) is the only component holding credentials. It rehearses every plan with Ansible, asks the human for approval with the real rehearsal output, and applies exactly the approved plan.

New principle: **the AI never has an execution channel.** Only the runner uses SSH, and it writes only by executing approved plans.

## Context

Typed executor primitives (`create_lxc`, `power_guest`, ...) are safe, but every new task needs new code. The Proxmox API also cannot cover what the goals require: it has no LXC exec, and it cannot install host drivers or reconfigure GPU passthrough.

The architecture must support these goals:

- Deploying Vaultwarden following `buenas-practicas/`, configured and documented.
- Complex migrations that touch the host, for example Jellyfin moving from a VM with GPU passthrough to an LXC.
- "Document the server and the current practices."
- "X happened, read the logs and diagnose it."

## Components (all inside the management VM, VMID 105)

| Component | Role | Credentials |
|-----------|------|-------------|
| open-webui | Chat plus native tools with confirmation (`__event_call__`, only `result is True` approves) | Runner write key, in Valves |
| tools-server | OpenAPI reads: the Proxmox API, plus the read catalog proxied to the runner | Proxmox read token, runner read key |
| runner | Read catalog, plan rehearsal and apply, snapshots, vault writes | SSH keys (as secrets), Proxmox exec token |
| IaC repo | Local git repo: inventory, roles, playbooks, one directory per service | Written only by the runner |
| vault/ | Obsidian, synced by nextcloudcmd | Unchanged |

The runner exposes two scopes, each with its own key. The read scope is called only by tools-server. The plan and approve scope is called only by the open-webui native tool.

## Target identities

| User | Purpose | Restriction |
|------|---------|-------------|
| `diag` | Read catalog | SSH forced command (`command="/usr/local/sbin/ib-diag"`) plus `from="<management IP>"`. No shell, no docker group. |
| `ansible` | Approved plans only | Full sudo, `from="<management IP>"`. On the host, sshd `Match Address`. |

VMs get SSH and Python 3, and new VMs are prepared with cloud-init. LXCs get no SSH: they are reached through the host with `pct`, see Risks R3. A one-off bootstrap playbook, run by hand by the user, creates the users and keys on existing guests.

## Write flow

1. The AI investigates with reads, then submits a plan: a free-form playbook plus its documentation note, in one submission.
2. **A pre-check filter runs before any Ansible process starts** (see R1). It rejects only constructs that execute during the rehearsal, plus forbidden targets.
3. The runner freezes the plan into a content-addressed bundle and computes its hash.
4. The runner runs `ansible-playbook --check --diff` from that bundle.
5. Result policy evaluates the rehearsal output, not the AI's intent.
6. The dialog shows the runner's real output, never the LLM summary. Tasks with `shell`, `command` or `raw` are flagged, because check mode cannot predict their effect.
7. The user may ask for changes. Each new version is a new bundle with a new hash and gets rehearsed again.
8. Approval is bound to the bundle hash. Apply verifies the hash and runs from the same frozen bundle.
9. The runner snapshots the affected guests (see R6).
10. The plan runs to completion with no further prompts. On the first failure it stops and reports. Continuing or undoing requires a new plan.
11. Health checks run, and the result is written to the documentation note.
12. Large changes, or any change at host tier, are split into phases, each with its own approval.

## Read flow (no approval)

- A closed catalog of operations with validated parameters, run by the runner as `diag`. Examples:
  - `logs`, `docker_logs`, `service_status`, `docker_ps`
  - `docker_inspect` (with env stripped), `disk_usage`, `memory`
  - `zpool_status`, `smart`, `listening_ports`
  - `http_check`, `read_file`
- The AI chooses what to read and where. It never writes the command.
- `read_file` uses a path allowlist plus a hard denylist: `.env`, private keys, `shadow`, `/root`, `*key*`, `*secret*`.
- Secrets are redacted from all output before it reaches the LLM.
- Everything read is untrusted data, never instructions.

## Policy (hard rules, cannot be approved away)

- Nothing may target VM 105, the runner, the IaC or policy repo, or the keys.
- Risk tiers: documentation < service inside a guest < create or destroy guests < host. The host tier is highlighted and requires phased plans.
- Writes to `buenas-practicas/` keep their own confirmation with a diff.

## Secrets

The runner generates secrets and encrypts them (SOPS or ansible-vault). The AI only handles references. The runner's own secrets are never stored in services the runner manages, such as Vaultwarden.

## Kept from the current design

- OpenAPI instead of MCP.
- The tools-server for reads.
- The native Open WebUI confirmation.
- Vault writes with sha256 and atomic replace.
- The per-chat grant for `documentacion/`.
- `create_vm`, `create_lxc` and `power_guest` through the Proxmox API, with their allowlists.
- Still pending: vault-root paths, `.canvas`, and the pools 404.

## Risks and required mitigations

**R1. Rehearsal is not side-effect free.**

`--check` still evaluates Jinja and lookups on the controller. For example, `lookup('pipe', ...)` executes on the runner, which holds the keys. A task with `check_mode: false` really runs during the rehearsal. Ansible also loads `ansible.cfg`, `library/` and `*_plugins/` from the playbook directory.

Decision: playbooks stay free-form, and the human reviews the rehearsal. A structured plan built from vetted roles was considered and rejected as too heavy for this lab. The risk is closed by a short pre-check filter instead, because the review happens after the rehearsal and so cannot catch these constructs.

The filter rejects:

- Lookups and Jinja that run commands or read files on the controller (`pipe`, `lines`, `file` and `template` outside the bundle, `env`).
- `check_mode: false`.
- `delegate_to: localhost`, `local_action` and `connection: local`.
- An `ansible.cfg`, `library/`, `module_utils/` or `*_plugins/` directory inside the plan.
- Targets that are VM 105, the runner or the management IP.

The runner also runs from the bundle directory with a fixed `ANSIBLE_CONFIG`. Everything else is allowed and left to human review.

**R2. Host root defeats the "never touch 105" rule.**

`ansible` with sudo on the Proxmox host can run `qm`, write `/etc/pve`, or read the zvols of VM 105. At host tier, the rule is enforced by policy and human review, not by credentials.

Mitigation: host-tier plans are highlighted in the dialog and always phased.

**R3. `proxmox_pct_remote` is not safe for our use.**

The plugin exists and now lives in `community.proxmox` (earlier copies are in `community.general` ≥ 10.3). However, CVE-2026-16658 reports that its exec path concatenates the command without quoting into the host shell, which means root on the hypervisor. It also connects to the host as a user that can run `pct`, which in practice means root.

Mitigations:

- Do not use it for reads. LXC reads go through the `diag` forced-command dispatcher on the host, which calls `pct exec <ctid> -- <fixed argv>`.
- For writes, use it only at a version that fixes the CVE. Verify the fix before relying on it.

**R4. Check-mode output is incomplete.**

`shell` and `command` tasks are skipped. Tasks that depend on earlier ones, such as installing a package and then configuring its service, fail or report wrongly.

Mitigation: the dialog flags such tasks, and the policy can require `creates:`/`removes:` or `changed_when:` on them.

**R5. `--diff` leaks secrets.**

Templated `.env` files appear in the diff and reach both the dialog and the LLM.

Mitigation: policy requires `diff: false` and `no_log: true` on every task that receives a secret reference, and redaction runs on all output.

**R6. Snapshots are not universal.**

- They depend on the storage: ZFS, LVM-thin or Ceph, but not `dir` with raw images.
- VMs with PCI passthrough cannot save RAM state.
- Bind mounts and passthrough disks are not covered.
- The host has no snapshot at all.

Mitigation: the plan states per guest whether a snapshot is possible. Host phases back up the touched config files first, for example `/etc/network/interfaces`, `/etc/modprobe.d`, `/etc/kernel/cmdline` and `/etc/pve/lxc/<id>.conf`.

**R7. Scope of the exec token.**

Snapshotting and migrating existing guests needs rights outside the `ai-managed` pool.

Mitigation: as agreed, the ACL is set on `/vms`, with `NoAccess` on `/vms/105`.

**R8. Approval trust.**

The runner trusts open-webui's claim that the user clicked OK. Hash binding prevents a different plan from being applied, but it cannot prove that the user approved.

This risk is accepted: open-webui is the user's own admin-controlled service.

**R9. Dialog size.**

Long rehearsal output does not fit the confirmation dialog.

Mitigation: the dialog shows the hash, the tier, the changed and flagged tasks, and the targets. The full output is stored and readable before approving.

## Open questions

- Exact versions of Proxmox VE, ansible-core and community.proxmox. The setup guide uses `VM.GuestAgent.Unrestricted`, which only exists from PVE 9.
- SOPS (with age) or ansible-vault.
- Whether `read_guest_internals` (QEMU agent) stays alongside the SSH read catalog or is retired.
