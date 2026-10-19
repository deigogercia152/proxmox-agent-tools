# ADR 0002: Manage the whole server in natural language, with the terminal as an option

- Status: Accepted. Phases 1 to 3 are implemented; phase 4 has apt diagnostics and snapshot retention, while campaigns and follow-ups are still design only.
- Date: 2026-10-19
- Amends: [ADR 0001](0001-ansible-runner.md) (target identities, LXC access, how guests are created, how plans accumulate)

## Decision

Every routine operation must have a path that starts and ends in the chat, behind the same human approval of ADR 0001. The terminal stays available, but it is never the only way to do something routine.

These parts of ADR 0001 stay as they are:

- The AI never has an execution channel.
- Approval is bound to the rehearsed bundle hash.
- The management VM is protected.
- Secrets are handled by reference.

## Context

Deploying Vaultwarden on VM 1000 was the first real use. Most of the friction was outside the chat:

| Step done by hand | Cause |
|-------------------|-------|
| Install Debian from the ISO, detach the ISO, set `onboot` | `create_vm` only boots an ISO. No action changes the config afterwards. |
| Edit `iac/inventory.yml` | No path through the chat. The model could not find the bootstrap docs either. |
| `ssh root@<ip>` once to accept the host key | The bootstrap does not handle first contact. |
| Enable `PermitRootLogin yes`, which stayed enabled | The bootstrap requires root with a password. Nothing reverts it. |
| Pin `vaultwarden/server:1.34.3` without checking it | No tool reads a registry. The browser extension later failed against that server. |
| Three rehearsal rounds | `--check` cannot run a service that an earlier apt task did not install, and nothing documents the pattern for that. |
| Health check against `127.0.0.1` failed | `http_check` only reaches loopback, and the service listened on `10.90.0.40`. |

The next requests must also work:

1. "Upgrade the Debian VMs to the next release". This is a fleet change: canary first, one guest at a time, snapshot, reboot, per-service health checks, stop on the first failure.
2. "Migrate Nginx Proxy Manager from its VM to plain nginx in an LXC". This needs plans that write to LXCs, readable NPM config, certificates re-issued rather than copied, Tailscale in an LXC (host tier), and a phased cut-over with rollback.
3. "Standardise users: root, diego and agent". This changes the runner's own access, so a mistake locks it out of every guest.

## Changes

### 1. One `agent` user with two keys, instead of `diag` and `ansible`

The read/write split moves from the user to the key. `agent` has full sudo. Its `authorized_keys` holds two lines:

- the read key: `restrict,from="<management>",command="sudo -n /usr/local/sbin/ib-diag"`;
- the write key: `from="<management>"`.

The read key still reaches only the closed catalog. The trade-off: the forced command and `restrict` are now the only fence on the read key, where before a separate unprivileged user was a second fence. `diego` is the human admin, with a personal key and sudo. `root` gets no SSH, console only.

The migration must never lock the runner out:

1. Add the new user and keys.
2. Prove the runner connects with them.
3. Switch the runner config.
4. Only then remove `diag` and `ansible`.

Each step is its own phase.

### 2. LXCs are reached over SSH, like VMs

LXC writes are blocked today, because `ALLOW_PCT_REMOTE=false` is set until CVE-2026-16658 is fixed. Containers get the same `agent` user, injected at creation with the Proxmox `ssh-public-keys` parameter, and the same baseline. This leaves one transport for every guest. The host's `lxc <ctid>` prefix stays for containers that are not enrolled. Cost: one more sshd per container, limited by `from=`.

### 3. Guests are cloned from a cloud-init template

`create_vm` clones a template prepared once on the host (Debian genericcloud image plus a cloud-init drive) instead of booting an ISO. User data creates `agent` with its two keys, installs `qemu-guest-agent`, and sets the address and `onboot`. The ISO path stays for special cases, such as Windows.

The Proxmox API cannot upload snippets. Custom user data (`cicustom`) is therefore placed on the host by a host-tier plan once. The plain `--sshkeys` path cannot carry `from=` options, so it is only a fallback.

### 4. The runner enrols machines, with confirmation

New actions, each with a dry-run and a confirmation dialog:

- `enroll_guest`
  1. Reads the guest's ed25519 host key through an authenticated channel: the QEMU guest agent, or `pct exec` through the host.
  2. Writes it to the runner's known_hosts.
  3. Adds the entry to `iac/inventory.yml` and commits it.

  The dialog shows the fingerprint and the inventory diff.
- `set_guest_options` covers `onboot`, detaching the ISO, removing a NIC, and changing cores and memory, all inside the existing allowlists.
- `retire_guest` removes the guest from the inventory and known_hosts. Destroying the guest is a separate, explicit step.

The manual bootstrap remains for guests installed by hand. It no longer needs an `ssh root@` first.

### 5. `iac/roles` is the source of truth

Free-form playbooks stay possible, but recurring knowledge lives in roles:

- `baseline` for every guest: users, sshd, guest agent, unattended upgrades, time zone;
- one role per service: Vaultwarden, nginx, and so on.

A plan may change a role and apply it. The role change is committed together with the applied plan. "Standardise users" becomes "edit `baseline`, apply it to the fleet", and a new guest gets the same role on its first plan.

### 6. Campaigns: multi-phase changes with state

A campaign groups plans that share one goal. Each phase is still rehearsed and approved separately. The campaign records what is done, what is next, and the rollback point. Fleet phases use `serial` and a canary. Phases that `--check` cannot predict, such as a release upgrade, rely on snapshots and post-apply health checks, and they say so in the report.

### 7. Diagnostics cover what plans need to know first

Phase 1 of this ADR adds:

- network state (addresses, routes, resolvers);
- DNS resolution;
- egress to an allowlist of package and image hosts;
- `http_check` against the target's own addresses;
- registry tag lookup, so images are pinned to tags and digests that exist.

Later phases add apt state (upgradable and held packages, third-party sources) and per-guest follow-ups, such as a leftover snapshot or a temporary sshd drop-in, that the chat can list instead of remembering.

## Roll-out

| Phase | Content | Unblocks |
|-------|---------|----------|
| 1 | Rehearsal guidance, `http_check` host, network diagnostics, image tags, bootstrap docs | The Vaultwarden friction |
| 2 | `agent`/`diego`/`root` identities and the `baseline` role | Use case 3 and a stable template |
| 3 | Cloud-init template, `enroll_guest`, `set_guest_options`, LXCs over SSH | Adding machines from the chat, use case 2 |
| 4 | Campaigns, apt diagnostics, snapshot retention, follow-ups | Use cases 1 and 2 end to end |

## Risks

- **R1:** The runner now decides which hosts it trusts. This is mitigated by reading host keys only through authenticated Proxmox channels, never by TOFU over the network, and by a confirmation dialog that shows the fingerprint.
- **R2:** One user carries both keys. If the forced command or `restrict` is bypassed, the read key gains sudo. `ib-diag` stays the only binary the read key can run, and it keeps validating every request on the target.
- **R3:** Updating `ib-diag` on targets currently needs the bootstrap. Until the `baseline` role ships it, new catalog operations fail on targets that still have the old `ib-diag`, with "Unknown operation".
