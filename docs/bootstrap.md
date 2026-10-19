# Bootstrap the targets

You run this once, by hand. It prepares the Proxmox host and every VM so the runner can read them as `diag` and apply approved plans as `ansible`. The runner never runs the bootstrap itself.

## Quick path

Run everything from `/opt/infra-brain` on the management VM, or from any machine that has `ansible-core`.

1. Generate the two key pairs. They stay in `secrets/`, which is git-ignored:

   ```bash
   mkdir -p secrets && chmod 700 secrets
   ssh-keygen -t ed25519 -N '' -C runner-diag    -f secrets/diag_ssh_key
   ssh-keygen -t ed25519 -N '' -C runner-ansible -f secrets/ansible_ssh_key
   openssl rand -base64 32 > secrets/vault_password
   chmod 400 secrets/*
   ```

2. Create the inventory. It is the single list of machines:

   ```bash
   mkdir -p iac && cp ansible/inventory.example.yml iac/inventory.yml
   # edit addresses, VMIDs and ib_management_address
   ```

3. Accept each target's host key once, after checking it (see [First contact](#first-contact-with-a-new-machine)).

4. Run the bootstrap with your own admin access. `--ask-pass` needs `sshpass` on this machine (`apt install sshpass`):

   ```bash
   ansible-galaxy collection install -r ansible/requirements.yml
   # Debian guests: the user you created in the installer, with sudo. No root login needed.
   ansible-playbook -i iac/inventory.yml ansible/bootstrap.yml -u <admin> --become --ask-pass --ask-become-pass
   # Proxmox host (it has no sudo): root
   ansible-playbook -i iac/inventory.yml ansible/bootstrap.yml -u root --ask-pass --limit pve
   ```

5. Check that it worked:

   ```bash
   ssh -i secrets/diag_ssh_key diag@192.168.1.10 memory           # prints free -h
   ssh -i secrets/diag_ssh_key diag@192.168.1.10 'bash -i'        # ib-diag: Unknown operation 'bash'
   ssh -i secrets/diag_ssh_key diag@192.168.1.10 'lxc 101 memory' # runs inside container 101
   ```

6. Restart the runner: `docker compose up -d --force-recreate runner`. Inventory edits apply without a restart, but `secrets/known_hosts` is mounted as a Docker secret. The bootstrap rewrites that file, and a running container keeps seeing the old copy, so the restart is needed after every bootstrap run.

## First contact with a new machine

Ansible checks host keys, so the first connection to a new machine fails with `Please add this host's fingerprint to your known_hosts file`. Do not turn the check off: accept the key only after you compare it with the one the machine shows on its own console.

1. In the Proxmox console of the guest: `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`
2. On the management VM:

   ```bash
   ssh-keyscan -t ed25519 <address> 2>/dev/null | ssh-keygen -lf -   # must print the same SHA256:...
   ssh-keyscan -t ed25519 <address> >> ~/.ssh/known_hosts             # only if it matched
   ```

If the fingerprints differ, stop: something else answers at that address.

## After the bootstrap

- If you enabled `PermitRootLogin yes` or `PasswordAuthentication yes` to run it, remove that drop-in and run `systemctl restart ssh`. The runner only needs the `diag` and `ansible` keys.
- Reserve the guest's address in your DHCP server. Host keys are stored by address, so a new address breaks the runner until you bootstrap again.

## Updating ib-diag on the targets

New read operations, such as `network` or `egress_check`, exist only on targets that have the new `ib-diag`. On an older target they fail with `Unknown operation`. After pulling a new version, update only the dispatcher. From the management VM, the runner's `ansible` key does it without any password:

```bash
ansible-playbook -i iac/inventory.yml ansible/bootstrap.yml --tags ib_diag \
  -u ansible --private-key secrets/ansible_ssh_key --become \
  --ssh-common-args '-o UserKnownHostsFile=secrets/known_hosts'
```

The target guard still runs with `--tags`, so the management VM is still refused.

## What the bootstrap creates

| Piece | Where | Effect |
|-------|-------|--------|
| `diag` user | Host and VMs | Its key has `restrict,from="<management>",command="sudo -n /usr/local/sbin/ib-diag"`. It gets no shell, no pty and no forwarding, and anything the client sends goes through `ib-diag`. |
| `/etc/sudoers.d/ib-diag` | Host and VMs | `diag` may run `ib-diag` with **no arguments** as root, and nothing else. The only thing passed through is `SSH_ORIGINAL_COMMAND`. |
| `/usr/local/sbin/ib-diag` | Host and VMs | The same file as `runner/app/catalog/ib_diag.py`. It validates the request again on the target and runs a fixed argv, never a shell. |
| `ansible` user | Host and VMs | Full sudo, key valid only `from="<management>"`. Used only to apply plans you approved. |
| `sshd_config.d/10-infra-brain.conf` | Host and VMs | `diag`, `ansible` and `agent` cannot authenticate from any other address. |
| `secrets/known_hosts` | Locally | Host keys of every target, one line per address. The runner uses `StrictHostKeyChecking=yes`. |

Some decisions to keep in mind:

- **LXCs get nothing.** `diag` reaches them through the host with `pct exec <ctid>`. Plans reach them with `community.proxmox.proxmox_pct_remote`. Keep `ALLOW_PCT_REMOTE=false` until the installed collection fixes CVE-2026-16658.
- **`diag` is never in the `docker` group.** Membership of that group is equivalent to root, so the bootstrap fails if it finds `diag` in it.
- **The management VM is refused.** Any host whose `ansible_host` equals `ib_management_address`, or whose VMID is protected, is refused before any change is made.

## One agent user instead of diag and ansible

Add `-e ib_identity=agent` to create a single `agent` user that holds both runner keys. The read key stays forced to `ib-diag`, and the write key gets full sudo. `diag` and `ansible` are left alone, so nothing that works today breaks. The same role runs from a plan in the chat, which is the usual path. [Identities](identities.md) explains the root, diego and agent model and how to move a target to `agent` without locking the runner out.

## Adding a machine later

1. Add it to `iac/inventory.yml`.
2. Accept its host key after checking it ([First contact](#first-contact-with-a-new-machine)).
3. Run the bootstrap with `--limit <name>`. Its host key is added to `secrets/known_hosts` and the other entries are kept.
4. Restart the runner, and clean up as described in [After the bootstrap](#after-the-bootstrap).

For guests created by the runner there is a path with no terminal: clone a cloud-init template and enroll it from the chat ([new-guest.md](new-guest.md)). This manual path remains for machines installed by hand.
