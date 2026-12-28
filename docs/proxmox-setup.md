# Proxmox setup: two tokens, one pool

The AI reads the whole cluster but can only change guests inside the `ai-managed` pool. The management VM is unreachable for writes even if the runner had a bug, because Proxmox itself refuses it.

## Quick path

Run on a Proxmox node shell as `root`. Replace `105` with the VMID of the `management` VM and `vmbr1` / `local-lvm` / `local` with your bridge and storages.

```bash
MGMT_VMID=105
BRIDGES="vmbr1"   # every bridge in ALLOWED_BRIDGES (config/runner.env), space separated
GUEST_VMID=101
TEMPLATE_VMID=9000   # cloud-init template, see cloud-init.md

# 1. Pool for everything the AI creates
pveum pool add ai-managed --comment "Guests managed by Infra-Brain"

# 2. Dedicated user (no password, tokens only)
pveum user add infra-brain@pve --comment "Infra-Brain AI tools"

# 3. Write role: create, configure and power guests (Cloudinit: user, key and address of cloned VMs)
pveum role add InfraBrainExec --privs "VM.Allocate VM.Audit VM.PowerMgmt \
  VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.Network VM.Config.Options \
  VM.Config.CDROM VM.Config.HWType VM.Config.Cloudinit Pool.Audit"

# Enrollment reads each new guest's SSH host key with the guest agent file-read endpoint.
# PVE 9 has a dedicated privilege; PVE 8 needs VM.Monitor instead. Verify the name on your
# version first (`pveum role list` shows the known privileges): a wrong name fails the command.
pveum role modify InfraBrainExec --append 1 --privs "VM.GuestAgent.FileRead"   # PVE 9
# pveum role modify InfraBrainExec --append 1 --privs "VM.Monitor"             # PVE 8

# Clone source: the cloud-init template only, never the rest of /vms.
pveum role add InfraBrainClone --privs "VM.Audit VM.Clone"

# 4. User ACLs (privilege-separated tokens get the INTERSECTION of user and token ACLs)
pveum acl modify / --users infra-brain@pve --roles PVEAuditor
pveum acl modify /pool/ai-managed --users infra-brain@pve --roles InfraBrainExec
pveum acl modify /storage/local-lvm --users infra-brain@pve --roles PVEDatastoreUser
pveum acl modify /storage/local --users infra-brain@pve --roles PVEDatastoreUser
for b in $BRIDGES; do pveum acl modify /sdn/zones/localnetwork/$b --users infra-brain@pve --roles PVESDNUser; done

# 5. Read token -> tools-server (PVEAuditor plus narrowly scoped VM guest inspection)
pveum user token add infra-brain@pve read --privsep 1
pveum acl modify / --tokens 'infra-brain@pve!read' --roles PVEAuditor

# QEMU Guest Agent exec requires VM.GuestAgent.Unrestricted, not VM.Monitor.
# Grant it only on VMs that the tool should inspect. It is unrestricted at the
# Proxmox API level; the tools-server's command allowlist is an additional fence.
pveum role add InfraBrainGuestInspect --privs "VM.GuestAgent.Unrestricted"
pveum acl modify /vms/$GUEST_VMID --users infra-brain@pve --roles InfraBrainGuestInspect
pveum acl modify /vms/$GUEST_VMID --tokens 'infra-brain@pve!read' --roles InfraBrainGuestInspect

# 6. Write token -> runner (pool, storages and bridge only)
pveum user token add infra-brain@pve exec --privsep 1
pveum acl modify /pool/ai-managed --tokens 'infra-brain@pve!exec' --roles InfraBrainExec
pveum acl modify /storage/local-lvm --tokens 'infra-brain@pve!exec' --roles PVEDatastoreUser
pveum acl modify /storage/local --tokens 'infra-brain@pve!exec' --roles PVEDatastoreUser
# A bridge in ALLOWED_BRIDGES without SDN.Use here (user AND token) fails create_vm at the config step.
for b in $BRIDGES; do pveum acl modify /sdn/zones/localnetwork/$b --tokens 'infra-brain@pve!exec' --roles PVESDNUser; done
pveum acl modify /vms/$TEMPLATE_VMID --users infra-brain@pve --roles InfraBrainClone
pveum acl modify /vms/$TEMPLATE_VMID --tokens 'infra-brain@pve!exec' --roles InfraBrainClone

# 7. Snapshots before every plan, and rollback, on ALL guests (also future ones).
#    The ACL on /vms is inherited by new guests; the more specific NoAccess below wins on 105.
pveum role add InfraBrainSnapshot --privs "VM.Audit VM.Snapshot VM.Snapshot.Rollback"
pveum acl modify /vms --users infra-brain@pve --roles InfraBrainSnapshot
pveum acl modify /vms --tokens 'infra-brain@pve!exec' --roles InfraBrainSnapshot

# 8. Explicit deny on the management VM for the write token (more specific path: wins over /vms)
pveum acl modify /vms/$MGMT_VMID --tokens 'infra-brain@pve!exec' --roles NoAccess
# Not on the user: the read token is user ∩ token, so a user-level NoAccess would also hide 105 from reads.
```

Copy each token secret (shown once) into `config/tools-server.env` and `config/runner.env`.

## Verify

```bash
pveum user permissions 'infra-brain@pve!exec' --path /vms/$MGMT_VMID   # expect: no privileges
pveum user permissions 'infra-brain@pve!exec' --path /vms/$GUEST_VMID  # expect: VM.Snapshot, VM.Snapshot.Rollback
pveum user permissions 'infra-brain@pve!exec' --path /pool/ai-managed  # expect: InfraBrainExec privileges
pveum user permissions 'infra-brain@pve!exec' --path /vms/$TEMPLATE_VMID # expect: VM.Clone among them
pveum user permissions 'infra-brain@pve!read' --path /                 # expect: audit privileges only
```

## Details

| Topic | Decision |
|-------|----------|
| Read token | `PVEAuditor` on `/`: lists nodes, network, storage, pools, guests and configs. For QEMU guest commands, add `VM.GuestAgent.Unrestricted` using `InfraBrainGuestInspect` only on explicitly approved `/vms/<VMID>` paths for both the user and the privilege-separated token. |
| Guest inspection | The native QEMU Guest Agent `exec` and `exec-status` endpoints require `VM.GuestAgent.Unrestricted`. `VM.Monitor` is not the required privilege. The application further restricts commands to a Python allowlist, but the Proxmox permission itself permits arbitrary QEMU Guest Agent commands; protect the token accordingly. |
| LXC inspection | The [Proxmox VE API Viewer](https://pve.proxmox.com/pve-docs/api-viewer/) does not expose a native LXC `exec` endpoint. `read_guest_internals` returns HTTP 501 for LXC rather than using SSH or a host-side command. There is no LXC exec privilege to add for this API route. |
| Write token | Only on `/pool/ai-managed`, the allowed storages and the allowed bridge. Guests outside the pool do not exist for it. |
| Cloning | `create_vm` with a template needs `VM.Clone` on the template (`/vms/9000`) and `VM.Config.Cloudinit` in the pool. The template stays outside `ai-managed`, so the runner can clone it but not change it. Preparation: [cloud-init.md](cloud-init.md). |
| Guest options | `set_guest_options` (onboot, eject ISO, remove a NIC, cores, memory) uses `VM.Config.Options`, `VM.Config.CDROM`, `VM.Config.Network`, `VM.Config.CPU` and `VM.Config.Memory`, all in `InfraBrainExec`. |
| Enrollment | Reads the guest's host key through the guest agent file-read endpoint: `VM.GuestAgent.FileRead` on PVE 9, `VM.Monitor` on PVE 8. Verify the privilege name on your version. |
| Snapshots | `InfraBrainSnapshot` on `/vms` so plans can snapshot (and roll back) existing guests outside the pool, and new guests need no extra grant. Disk-only snapshots (`vmstate=0`) also work with PCI passthrough; storage support is checked per guest with the `feature` API. |
| Management VM | Never in `ai-managed`, `NoAccess` for the write token on `/vms/105` (more specific than `/vms`, so it wins), and listed in `PROTECTED_VMIDS` and `MANAGEMENT_ADDRESSES`. |
| Network | Put `ALLOWED_BRIDGES` on a bridge/VLAN separated from the management VM, so new guests cannot reach it. |
| VMIDs | The runner picks VMIDs in `AI_VMID_MIN..AI_VMID_MAX`. Keep that range free of other guests. |

> Privilege names change between Proxmox releases (for example `SDN.Use` arrived with PVE 8). If a create fails with `403`, check `journalctl -u pveproxy` for the missing privilege and add only that one to `InfraBrainExec`.

## Checklist

- [ ] `management` VM is not a member of `ai-managed`.
- [ ] `pveum user permissions` for the write token on `/vms/105` is empty although `/vms` has `InfraBrainSnapshot`.
- [ ] `pveum user permissions` for the write token on the management VM shows nothing.
- [ ] Both tokens were created with `--privsep 1`.
- [ ] The cloud-init template is not a member of `ai-managed`, and the write token has `VM.Clone` on it.
- [ ] The read token has `VM.GuestAgent.Unrestricted` only on the approved VMIDs, if guest inspection is needed.
