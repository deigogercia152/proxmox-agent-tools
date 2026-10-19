# Identities on the targets

Every target ends up with three accounts. Moving a target to this model is done from the chat, one target at a time, and the runner never loses access on the way. The decision is in [ADR 0002](adr/0002-natural-language-management.md).

| Account | Who uses it | How |
|---------|-------------|-----|
| `root` | Nobody over SSH | Console only. The `baseline` role turns root SSH off. |
| `diego` | You | Your own SSH keys, sudo. Passwords are off for SSH. |
| `agent` | The runner | Two keys, both valid only from the management VM. The **read key** is forced to `sudo -n /usr/local/sbin/ib-diag` with `restrict`, so it reaches only the read catalog. The **write key** has full sudo and applies the plans you approved. |

Before this model, the runner used two users: `diag` (read key) and `ansible` (write key). The fence now sits on the key instead of the user. The trade-off: if the forced command or `restrict` were bypassed, the read key would gain sudo. `ib-diag` remains the only program the read key can run, and it validates every request on the target.

## Migrate a target without locking the runner out

Each step is a separate plan or edit. Do the next step only after the previous one worked.

1. **Add `agent`.** Ask for a plan that applies `ib_access` with `ib_identity: agent`. It creates `agent`, writes its two keys and its sudo rule, and installs `ib-diag`. It does not touch `diag` or `ansible`, because the plan itself is connected as `ansible`.

   ```yaml
   - hosts: media
     roles:
       - role: ib_access
         vars:
           ib_identity: agent
   ```

2. **Switch the runner for that target.** For a guest enrolled from the chat, run `enroll_guest` again with `read_user: agent` and `write_user: agent`. For a machine you listed yourself, set both users in `iac/inventory.yml`:

   ```yaml
   media:
     ansible_host: 10.0.0.20
     ib_vmid: 110
     ib_read_user: agent
     ib_write_user: agent
   ```

3. **Prove it works.** Run any diagnostic on the target from the chat, for example its network state. If it fails, set the two vars back and nothing else changed.

4. **Remove the legacy users.** Ask for a plan with `ib_remove_legacy: true`. It removes `diag`, `ansible`, their homes and `/etc/sudoers.d/ib-diag` and `/etc/sudoers.d/ib-ansible`. The role refuses this unless `ib_identity` is `agent` and the plan connects as a user other than `diag` or `ansible`.

   ```yaml
   - hosts: media
     roles:
       - role: ib_access
         vars:
           ib_identity: agent
           ib_remove_legacy: true
   ```

5. **Change the defaults.** When every target uses `agent`, set `RUNNER_READ_USER=agent` and `RUNNER_WRITE_USER=agent` in `config/runner.env`, restart the runner, and drop the per-target vars.

The runner fills in the management address, its public keys and the `ib-diag` source itself (see [managed roles](plans.md#managed-roles)), so the plan carries no keys.

For a new machine bootstrapped by hand, `-e ib_identity=agent` creates `agent` from the start (see [bootstrap](bootstrap.md#one-agent-user-instead-of-diag-and-ansible)).

## Apply the baseline

Once the target is on `agent`, apply `baseline`. It creates `diego` with exactly the keys you give, adds it to `sudo`, turns root SSH and password login off, installs the QEMU guest agent on VMs, enables unattended upgrades and sets the time zone.

```yaml
- hosts: media
  roles:
    - role: baseline
      vars:
        baseline_admin_keys:
          - ssh-ed25519 AAAA... diego@laptop
        baseline_timezone: Europe/Madrid
```

| Var | Default | Meaning |
|-----|---------|---------|
| `baseline_admin_user` | `diego` | The human admin. |
| `baseline_admin_keys` | none, required | Public keys for the admin. The list is exclusive: other keys are removed. |
| `baseline_admin_nopasswd` | `true` | sudo without a password. With `false`, set the admin's password by hand first. |
| `baseline_timezone` | `Etc/UTC` | Time zone. |
| `baseline_guest_agent` | `true` on VMs | Installs and starts `qemu-guest-agent`. Enable the QEMU Guest Agent option on the VM in Proxmox too, or the service cannot start. |

Some decisions to keep in mind:

- **It refuses targets reached as root.** Turning root SSH off would lock the runner out, so migrate the target to `agent` first.
- **The effective config is checked.** sshd keeps the first value it reads, and Debian reads `sshd_config.d/*.conf` in name order. A drop-in read earlier, such as the `00-root-bootstrap.conf` left by the bootstrap, beats `05-baseline.conf`. The role lists such files during the rehearsal, and after apply it fails if `sshd -T` does not show `permitrootlogin no` and `passwordauthentication no`.
