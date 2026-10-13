# Deploy on the management VM

Clone this repository as `/opt/infra-brain`, keep the vault and Open WebUI data next to it (both git-ignored), and register the two pieces in Open WebUI.

## Quick path

```bash
cd /opt/infra-brain
cp config/tools-server.env.example config/tools-server.env   # fill TOOLS_API_KEY + read token
cp config/executor.env.example config/executor.env           # fill EXECUTOR_API_KEY + write token + policy
chmod 600 config/*.env
echo "VAULT_UID=$(stat -c %u vault/documentacion)" >> .env
echo "VAULT_GID=$(stat -c %g vault/documentacion)" >> .env
docker compose up -d --build
```

Then in Open WebUI (as admin):

1. **Read tools** — Admin Settings → External Tools → add OpenAPI server `http://tools-server:8000`, auth *Bearer* with `TOOLS_API_KEY`.
2. **Write tools** — Workspace → Tools → new tool → paste `openwebui/infra_brain_actions.py` → open its Valves and set `executor_api_key` to `EXECUTOR_API_KEY`.
3. Enable both for your model (Workspace → Models → Tools).
4. Admin Settings → General → disable new sign-ups: your Open WebUI login is the approval key.

## Verify

| Ask the model | Expected |
|---------------|----------|
| "List my Proxmox guests" | `list_guests` result, no dialog. |
| "Document the cluster in servers/overview.md" | One dialog *Allow documentation writes?*, then the note appears in Obsidian after the next sync. |
| "Reboot guest 1000" | Dialog with the plan from the executor; nothing happens until you click OK. |
| "Reboot the management VM" | Refused: `403 ... is protected` / not in pool. |

## Vault sync (nextcloudcmd)

`nextcloudcmd` runs one sync and exits, so schedule it. Example systemd timer on the management VM:

```ini
# /etc/systemd/system/vault-sync.service
[Service]
Type=oneshot
User=vault
ExecStart=/usr/bin/nextcloudcmd -n --non-interactive --path /Documentacion /opt/infra-brain/vault/documentacion https://cloud.example.com
ExecStart=/usr/bin/nextcloudcmd -n --non-interactive --path /BuenasPracticas /opt/infra-brain/vault/buenas-practicas https://cloud.example.com

# /etc/systemd/system/vault-sync.timer
[Timer]
OnBootSec=1min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
```

Credentials go in `~vault/.netrc` (`machine cloud.example.com login <user> password <app-password>`) and `-n` makes nextcloudcmd read them. Share `buenas-practicas` read-only in Nextcloud too, so the read-only rule also holds on the server side.

## How the vault is treated

| Rule | Why |
|------|-----|
| Hidden files and `*(conflicted copy*)` are ignored by reads | They are Obsidian state, sync databases or conflicts, not notes. |
| Writes use a `.`-prefixed temp file + rename | A sync run never uploads a half-written note. |
| Updates need the note's current sha256 | An edit you made in Obsidian is never overwritten; the AI must re-read and merge. |
| No git inside the vault | Nextcloud file versions are the undo history. |

## Security checklist

- [ ] `executor` is **not** registered as a tool server and has no published port.
- [ ] `TOOLS_API_KEY` and `EXECUTOR_API_KEY` are different, 32+ characters.
- [ ] No Open WebUI code execution backend (Jupyter) is attached to the `tools` network.
- [ ] Nothing in compose mounts `/var/run/docker.sock` or `/opt/infra-brain`.
- [ ] Tool code changes only through git + `docker compose up -d --build` run by you.
