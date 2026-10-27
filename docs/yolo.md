# Yolo mode

For the times the tools do not cover what has to be done (a shell on a guest, `pct exec`, editing a file by hand), Yolo mode gives the AI a root shell on the targets you choose, for a short time, without a prompt per command. Only you can switch it on, and only outside the chat.

## Use

On the management VM:

```bash
sudo ib-yolo on --ttl 30m --scope guest-nw,1001 --reason "migrar caddy a mano"
sudo ib-yolo status
sudo ib-yolo off          # stops it at once
```

- `--ttl`: 30 minutes by default, 2 hours at most. It expires by itself.
- `--scope`: target names or VMIDs. Everything else works as always.
- `--reason`: required; it names the change note.

While it is on, `yolo_exec(target, command)` and `yolo_write_file(target, path, content)` run as root on those targets (their own SSH with the runner's write key and `sudo`, or `pct exec` through the host for containers reached that way). `yolo_status` and `runner_status` show the state.

## Guarantees

| What | How |
|------|-----|
| The AI cannot switch it on | The state file (`/var/lib/infra-brain/yolo/state.json`) is written only by `ib-yolo`. The runner mounts it read-only and has no route that writes it; the management VM is never a target, so no plan or Yolo command reaches it. A state longer than 2 hours, or one that starts in the future, is ignored. |
| Scope | Targets outside `--scope` are refused, and protected targets (the management VM, `PROTECTED_VMIDS`) even inside it. |
| Everything is recorded | Each command or file (path and sha256), its exit code and the end of its output (redacted) go to the Yolo log (`/var/log/infra-brain/yolo/yolo.log`), which no route can clear; `ib-yolo on` makes it append-only with `chattr +a` when it exists. A summary goes to `documentacion/cambios/<date>-yolo-<reason>.md`. |
| Snapshot | The first command on each guest of an activation takes a Proxmox snapshot `yolo-<id>` (no older snapshot is deleted). If the storage cannot, the result says so. The host has no snapshot. |
| Limits that hold anyway | Refused by pattern: rebooting or powering off the Proxmox host (the AI's session runs on it), deleting snapshots or backups, touching the Yolo state or log. These match the command text: they are a fence, not a sandbox. Not sending secrets out of the home lab is a rule for the AI ([CLAUDE.md](../claude/CLAUDE.md)), not something the runner can check. |
| Claude Code | The approval hook answers `allow` for `yolo_exec` and `yolo_write_file` because the runner refuses them unless Yolo is on for that target. No other tool is relaxed and `bypassPermissions` stays disabled. To be asked for each command even in Yolo, add both tools to `ask` in the settings. |

## Install

```bash
sudo install -m 0755 scripts/ib-yolo /usr/local/sbin/ib-yolo
sudo install -d -m 0755 /var/lib/infra-brain/yolo
sudo install -d -o vault -g vault -m 0750 /var/log/infra-brain/yolo      # the runner's user (VAULT_UID)
```

```yaml
# docker-compose.override.yml
services:
  runner:
    volumes:
      - /var/lib/infra-brain/yolo:/run/ib-yolo:ro
      - /var/log/infra-brain/yolo:/data/yolo:rw
```

```bash
# config/runner.env
YOLO_STATE_FILE=/run/ib-yolo/state.json
YOLO_LOG_FILE=/data/yolo/yolo.log
```

Without `YOLO_STATE_FILE` the routes answer 503 and nothing changes.
