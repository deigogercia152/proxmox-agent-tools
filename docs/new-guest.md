# A new guest from the chat

The whole path from "create a VM for X" to a configured service, with no terminal. Each write opens a confirmation dialog.

## Once, on the host

Prepare the cloud-init template ([cloud-init.md](cloud-init.md)), set `ALLOWED_VM_TEMPLATES` and give the runner token the clone and guest-agent privileges ([proxmox-setup.md](proxmox-setup.md)).

## Every new guest

| Step | Tool | What happens |
|------|------|--------------|
| 1 | `create_vm` with `template` | Full clone into the AI pool, `ciuser=agent` with the runner write key, the address (DHCP or static), `onboot=1`, disk resized, started. |
| 2 | `enroll_guest` | Reads the ed25519 host key through the QEMU guest agent, shows its fingerprint, then writes `iac/enrolled.yml` and `iac/known_hosts` and commits them. The guest now appears in `list_targets`. |
| 3 | `propose_plan` with the managed roles | `ib_access` (`ib_identity: agent`) installs ib-diag and the two `agent` keys with their restrictions; `baseline` adds the admin user, turns root and password SSH off, and enables the guest agent and unattended upgrades. |
| 4 | Diagnostics | `network`, `egress_check`, `apt_status`: the guest can install and pull before the service plan. |
| 5 | `image_tags` / `image_digest`, then `propose_plan` | The service itself, pinned to a tag that exists. |

Until step 3 is applied, diagnostics on the guest fail: ib-diag and the read key are not there yet.

An example for step 3:

```yaml
- hosts: vault
  roles:
    - role: ib_access
      vars: {ib_identity: agent}
    - role: baseline
      vars:
        baseline_admin_keys: ["ssh-ed25519 AAAA... diego@laptop"]
        baseline_timezone: Europe/Madrid
```

## LXCs

`create_lxc` puts the runner write key in root's `authorized_keys`. Enroll the container with its `address`: it is then reached over its own SSH (`ib_connection: ssh`), as `root` for plans until `ib_access` has run. Then enroll it again with `write_user: agent` and apply `baseline`, which refuses to run while the runner connects as root. Without an `address`, the container is read through the Proxmox host and plans need `ALLOW_PCT_REMOTE=true`.

## Files the runner owns

| File | Content |
|------|---------|
| `iac/enrolled.yml` | Inventory entries of enrolled guests (JSON, valid YAML). Loaded together with `iac/inventory.yml`; a name in both is an error. |
| `iac/known_hosts` | Their host keys, trusted next to `secrets/known_hosts`. |

To run the manual bootstrap or `ansible-playbook` on an enrolled guest, pass both inventories: `-i iac/inventory.yml -i iac/enrolled.yml`. Machines you added to `iac/inventory.yml` yourself stay yours: `enroll_guest` refuses them.

## Known limits

- If `resize` or the cloud-init config fails after the clone, the VM stays in the pool half-configured. Use a `disk_gb` at least as large as the template disk.
- Until `ib_access` runs, the `agent` user of a clone accepts the runner write key from any address: cloud-init cannot set `from=`. Apply step 3 right after enrolling.
- The runner injects the first `MANAGEMENT_ADDRESSES` entry as `ib_management_address`. Keep it equal to the inventory value, or re-applying `ib_access` rewrites `from=` and locks the runner out.
- `baseline` refuses LXCs reached through the host (`pct`): they always connect as root.
- Re-enrolling a guest at a new address leaves its old `known_hosts` line behind.


## One-call LXC (2026-10-27)

`create_lxc` takes `extra_nets`, `features`, `devices`, `timezone`, `nameservers` and `onboot`, so a container like `guest-nw` (a second NIC on `vmbr2`, `/dev/net/tun`, nesting, Europe/Madrid, start on boot) is created in one call instead of a temporary `vmbr1` NIC plus a host plan. Each extra is checked against the policy: bridges from `ALLOWED_BRIDGES`, features from `LXC_ALLOWED_FEATURES`, devices from `LXC_ALLOWED_DEVICES`. Both lists are empty by default, so nothing changes until you fill them. Bind mounts are refused: Proxmox lets only `root@pam` set them, so they still need a phased host plan. Proxmox may also refuse some features or devices to an API token; its error is returned as is.

The container gets no root password: enter it with `pct enter <vmid>` on the host, or over SSH with the runner's key once enrolled.

Then `enroll_guest(name, vmid, address="auto")` reads the container's address from Proxmox and compares its host key with the fingerprints Proxmox logged when it created the container (`vzcreate` task). A key that is not among them is refused; with no log, the result says to compare it on the console. Then one plan with `ib_access`, `baseline` and, for fixed DNS on DHCP, `ib_dns`.
