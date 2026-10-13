# Proxmox setup: two tokens, one pool

The AI reads the whole cluster but can only change guests inside the `ai-managed` pool. The management VM is unreachable for writes even if the executor had a bug, because Proxmox itself refuses it.

## Quick path

Run on a Proxmox node shell as `root`. Replace `100` with the VMID of the `management` VM and `vmbr1` / `local-lvm` / `local` with your bridge and storages.

```bash
MGMT_VMID=100
BRIDGE=vmbr1

# 1. Pool for everything the AI creates
pveum pool add ai-managed --comment "Guests managed by Infra-Brain"

# 2. Dedicated user (no password, tokens only)
pveum user add infra-brain@pve --comment "Infra-Brain AI tools"

# 3. Write role: create, configure and power guests
pveum role add InfraBrainExec --privs "VM.Allocate VM.Audit VM.PowerMgmt \
  VM.Config.CPU VM.Config.Memory VM.Config.Disk VM.Config.Network VM.Config.Options \
  VM.Config.CDROM VM.Config.HWType Pool.Audit"

# 4. User ACLs (privilege-separated tokens get the INTERSECTION of user and token ACLs)
pveum acl modify / --users infra-brain@pve --roles PVEAuditor
pveum acl modify /pool/ai-managed --users infra-brain@pve --roles InfraBrainExec
pveum acl modify /storage/local-lvm --users infra-brain@pve --roles PVEDatastoreUser
pveum acl modify /storage/local --users infra-brain@pve --roles PVEDatastoreUser
pveum acl modify /sdn/zones/localnetwork/$BRIDGE --users infra-brain@pve --roles PVESDNUser

# 5. Read token -> tools-server (PVEAuditor only)
pveum user token add infra-brain@pve read --privsep 1
pveum acl modify / --tokens 'infra-brain@pve!read' --roles PVEAuditor

# 6. Write token -> executor (pool, storages and bridge only)
pveum user token add infra-brain@pve exec --privsep 1
pveum acl modify /pool/ai-managed --tokens 'infra-brain@pve!exec' --roles InfraBrainExec
pveum acl modify /storage/local-lvm --tokens 'infra-brain@pve!exec' --roles PVEDatastoreUser
pveum acl modify /storage/local --tokens 'infra-brain@pve!exec' --roles PVEDatastoreUser
pveum acl modify /sdn/zones/localnetwork/$BRIDGE --tokens 'infra-brain@pve!exec' --roles PVESDNUser

# 7. Explicit deny on the management VM for the write token
pveum acl modify /vms/$MGMT_VMID --tokens 'infra-brain@pve!exec' --roles NoAccess
```

Copy each token secret (shown once) into `config/tools-server.env` and `config/executor.env`.

## Verify

```bash
pveum user permissions 'infra-brain@pve!exec' --path /vms/$MGMT_VMID   # expect: no privileges
pveum user permissions 'infra-brain@pve!exec' --path /pool/ai-managed  # expect: InfraBrainExec privileges
pveum user permissions 'infra-brain@pve!read' --path /                 # expect: audit privileges only
```

## Details

| Topic | Decision |
|-------|----------|
| Read token | `PVEAuditor` on `/`: lists nodes, network, storage, pools, guests and configs. No write privilege. |
| Write token | Only on `/pool/ai-managed`, the allowed storages and the allowed bridge. Guests outside the pool do not exist for it. |
| Management VM | Never in `ai-managed`, `NoAccess` for the write token, and listed in `PROTECTED_VMIDS` (third fence). |
| Network | Put `ALLOWED_BRIDGES` on a bridge/VLAN separated from the management VM, so new guests cannot reach it. |
| VMIDs | The executor picks VMIDs in `AI_VMID_MIN..AI_VMID_MAX`. Keep that range free of other guests. |

> Privilege names change between Proxmox releases (for example `SDN.Use` arrived with PVE 8). If a create fails with `403`, check `journalctl -u pveproxy` for the missing privilege and add only that one to `InfraBrainExec`.

## Checklist

- [ ] `management` VM is not a member of `ai-managed`.
- [ ] `pveum user permissions` for the write token on the management VM shows nothing.
- [ ] Both tokens were created with `--privsep 1`.
