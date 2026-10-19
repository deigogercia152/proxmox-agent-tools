# Cloud-init template: VMs that boot installed

`create_vm` with `template` clones a template prepared once on the Proxmox host. The clone boots Debian already installed, with user `agent` holding the runner's write key, the requested address (DHCP or static IPv4), `onboot=1` and its disk grown to `disk_gb`. No installer, no console.

The ISO path (`create_vm` with `iso`) stays for special cases such as Windows.

## What the runner does

1. Full clone of the template into the AI pool, on the requested storage, with the first free VMID of the AI range.
2. Waits for the clone task to finish; a failed task stops here.
3. Sets `cores`, `memory`, `ciuser=agent`, `sshkeys` (the runner write key), `ipconfig0`, `net0` on the requested bridge, `onboot=1` and `agent=1`.
4. Resizes `scsi0` to `disk_gb` (it can only grow: keep `disk_gb` above the image size, about 3 GB).
5. Starts the VM, unless `start` is false.

The confirmation dialog shows every one of these values before anything runs.

## Prepare the template (once, on the host)

Run on a Proxmox node shell as `root`. Replace the VMID, storage and bridge with yours. Keep the template VMID **outside** the AI range and **outside** the `ai-managed` pool, so the AI can clone it but never change it.

> These commands were written from the Proxmox and Debian documentation and not run against a host from this repository. Check each step's output, in particular the image URL and the imported disk name.

```bash
TEMPLATE_VMID=9000
STORAGE=local-lvm
BRIDGE=vmbr1
IMAGE=debian-13-genericcloud-amd64.qcow2

# 1. Debian cloud image (genericcloud: no hardware drivers, smaller).
#    Check the current path at https://cloud.debian.org/images/cloud/
cd /root
wget "https://cloud.debian.org/images/cloud/trixie/latest/$IMAGE"

# 2. Install qemu-guest-agent INTO the image. genericcloud images do not ship it, and
#    enrollment reads the guest's SSH host key through the guest agent.
apt install -y libguestfs-tools
virt-customize -a "$IMAGE" --install qemu-guest-agent

# 3. VM shell with a serial console (cloud images expect one) and the guest agent enabled.
qm create $TEMPLATE_VMID --name debian-13-cloud --ostype l26 --cores 1 --memory 1024 \
  --scsihw virtio-scsi-single --net0 virtio,bridge=$BRIDGE \
  --serial0 socket --vga serial0 --agent 1

# 4. Import the image as the boot disk and add the cloud-init drive on ide2.
qm importdisk $TEMPLATE_VMID "$IMAGE" $STORAGE
qm config $TEMPLATE_VMID | grep unused          # e.g. unused0: local-lvm:vm-9000-disk-0
qm set $TEMPLATE_VMID --scsi0 $STORAGE:vm-$TEMPLATE_VMID-disk-0 --boot order=scsi0 \
  --ide2 $STORAGE:cloudinit

# 5. Freeze it.
qm template $TEMPLATE_VMID
```

Then allow it in `config/runner.env` and restart the runner:

```bash
ALLOWED_VM_TEMPLATES=9000
```

`get_proxmox_policy` lists it under `vm_templates`.

## Permissions

The write token needs `VM.Clone` on the template and `VM.Config.Cloudinit` in the pool. See [proxmox-setup.md](proxmox-setup.md).

## Troubleshooting

| Symptom | Check |
|---------|-------|
| Create fails with `403` | `journalctl -u pveproxy` names the missing privilege; usually `VM.Clone` on `/vms/<template>`. |
| Resize fails | `disk_gb` is smaller than the template disk. Use a larger size. |
| The guest has no address in Proxmox | The guest agent is missing from the image: repeat step 2 and rebuild the template. |
| SSH as `agent` is refused | `qm cloudinit dump <vmid> user` shows the key that was injected. |

The ADR behind this flow is [0002](adr/0002-natural-language-management.md), section 3.
