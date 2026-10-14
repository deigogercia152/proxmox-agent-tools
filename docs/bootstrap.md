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

3. Run the bootstrap with your own admin access:

   ```bash
   ansible-galaxy collection install -r ansible/requirements.yml
   ansible-playbook -i iac/inventory.yml ansible/bootstrap.yml -u root --ask-pass
   ```

4. Check that it worked:

   ```bash
   ssh -i secrets/diag_ssh_key diag@192.168.1.10 memory           # prints free -h
   ssh -i secrets/diag_ssh_key diag@192.168.1.10 'bash -i'        # ib-diag: Unknown operation 'bash'
   ssh -i secrets/diag_ssh_key diag@192.168.1.10 'lxc 101 memory' # runs inside container 101
   ```

5. Restart the runner so it loads the secrets: `docker compose up -d runner`.

## What the bootstrap creates

| Piece | Where | Effect |
|-------|-------|--------|
| `diag` user | Host and VMs | Its key has `restrict,from="<management>",command="sudo -n /usr/local/sbin/ib-diag"`. It gets no shell, no pty and no forwarding, and anything the client sends goes through `ib-diag`. |
| `/etc/sudoers.d/ib-diag` | Host and VMs | `diag` may run `ib-diag` with **no arguments** as root, and nothing else. The only thing passed through is `SSH_ORIGINAL_COMMAND`. |
| `/usr/local/sbin/ib-diag` | Host and VMs | The same file as `runner/app/catalog/ib_diag.py`. It validates the request again on the target and runs a fixed argv, never a shell. |
| `ansible` user | Host and VMs | Full sudo, key valid only `from="<management>"`. Used only to apply plans you approved. |
| `sshd_config.d/10-infra-brain.conf` | Host and VMs | `diag` and `ansible` cannot authenticate from any other address. |
| `secrets/known_hosts` | Locally | Host keys of every target, one line per address. The runner uses `StrictHostKeyChecking=yes`. |

Some decisions to keep in mind:

- **LXCs get nothing.** `diag` reaches them through the host with `pct exec <ctid>`. Plans reach them with `community.proxmox.proxmox_pct_remote`. Keep `ALLOW_PCT_REMOTE=false` until the installed collection fixes CVE-2026-16658.
- **`diag` is never in the `docker` group.** Membership of that group is equivalent to root, so the bootstrap fails if it finds `diag` in it.
- **The management VM is refused.** Any host whose `ansible_host` equals `ib_management_address`, or whose VMID is protected, is refused before any change is made.

## Adding a machine later

1. Add it to `iac/inventory.yml`.
2. Run the bootstrap with `--limit <name>`. Its host key is added to `secrets/known_hosts` and the other entries are kept.

New VMs created with cloud-init can receive the same users and keys at first boot instead.
