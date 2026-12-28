# Deploy on the management VM

Clone this repository as `/opt/infra-brain`, keep the vault, the IaC repo, the runner secrets and the Open WebUI data next to it (all git-ignored), and register the two pieces in Open WebUI.

## Quick path

```bash
cd /opt/infra-brain
cp config/tools-server.env.example config/tools-server.env   # TOOLS_API_KEY, read token, RUNNER_READ_KEY
cp config/runner.env.example config/runner.env               # RUNNER_API_KEY, RUNNER_READ_KEY, write token, policy
cp config/litellm.env.example config/litellm.env             # ANTHROPIC_API_KEY, LITELLM_MASTER_KEY (docs/llm-proxy.md)
chmod 600 config/*.env
echo "VAULT_UID=$(stat -c %u vault)" >> .env
echo "VAULT_GID=$(stat -c %g vault)" >> .env
mkdir -p runner-data && chown "$(stat -c %u:%g vault)" runner-data iac
# secrets/ and iac/inventory.yml: see docs/bootstrap.md (keys must be readable by VAULT_UID)
docker compose --profile webui up -d --build
```

Each front end is a compose profile; tools-server and the runner start with any of them:

| Command | Starts |
|---|---|
| `docker compose --profile webui up -d` | Open WebUI, LiteLLM and tool-sync |
| `docker compose --profile claude up -d` | The Claude Code container and mcp-actions ([claude-code.md](claude-code.md); the first time use `scripts/ib-claude up` to log in) |
| `docker compose --profile webui --profile claude up -d` | Everything |

Add `--build` after a `git pull`. A plain `docker compose up -d` starts only tools-server and the runner.

Three different keys: `TOOLS_API_KEY` (Open WebUI → tools-server), `RUNNER_READ_KEY` (tools-server → runner, diagnostics only) and `RUNNER_API_KEY` (native tool → runner: writes and plans).

Then in Open WebUI (as admin):

1. **Read tools** — Admin Settings → External Tools → add OpenAPI server `http://tools-server:8000`, auth *Bearer* with `TOOLS_API_KEY`.
2. **Write tools** — installed and updated by the one-shot `tool-sync` service on every `docker compose up`; never paste the code by hand. Once: Admin Settings → General → enable API keys, create an API key for your admin user (Settings → Account), copy `config/tool-sync.env.example` to `config/tool-sync.env` and set `OPEN_WEBUI_ADMIN_KEY` (and optionally `RUNNER_API_KEY`, used as the `runner_api_key` valve only when the tool is first created). Check the result with `docker compose logs tool-sync`: `created`, `updated` or `unchanged`. If you created the tool by hand before, set `TOOL_ID` to its id or delete it first.
3. **Model connection** — Claude goes through the `litellm` proxy for prompt caching: add `http://litellm:4000/v1` as OpenAI API connection, see [llm-proxy.md](llm-proxy.md).
4. Enable both tool sets for your model (Workspace → Models → Tools).
5. Admin Settings → General → disable new sign-ups: your Open WebUI login is the approval key.

## Verify

| Ask the model | Expected |
|---------------|----------|
| "List my Proxmox guests" | `list_guests` result, no dialog. |
| "Show the last 50 lines of nginx on media" | `logs` result, no dialog, secrets redacted. |
| "Document the cluster in documentacion/overview.md" | One dialog *Allow documentation writes?*, then the note appears in Obsidian after the next sync. |
| "Add a best practice about pinned image tags" | A dialog with the diff of `buenas-practicas/...`, every time. |
| "Reboot guest 1000" | Dialog with the plan from the runner; nothing happens until you click OK. |
| "Deploy Vaultwarden on media" | `propose_plan`: the real `--check --diff` report attached below the reply as a source, no dialog. |
| "Apply it" | `apply_plan`: a short dialog with the plan id, hash, targets and warnings; nothing runs until you click OK. |
| "Reboot the management VM" / "read logs on management" | Refused: `403 ... is protected`. |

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

Credentials go in `~vault/.netrc` (`machine cloud.example.com login <user> password <app-password>`) and `-n` makes nextcloudcmd read them. Both folders need write access in the Nextcloud share: `buenas-practicas/` changes are approved one by one on their diff, and Nextcloud versions are the undo.

### Sync status and sync on demand (optional)

With this, every runner write asks for a sync at once (no 2-minute wait, so a note the user is moving in Obsidian is not resurrected by an old copy), and `vault_sync_status` shows the last run and the conflict copies. Replace the service above with [`scripts/vault-sync.sh`](../scripts/vault-sync.sh), which runs the same `nextcloudcmd` calls and writes `status.json`, and add a path unit:

```ini
# /etc/default/vault-sync
NC_URL=https://cloud.example.com

# /etc/systemd/system/vault-sync.service
[Service]
Type=oneshot
User=vault
EnvironmentFile=/etc/default/vault-sync
ExecStart=/opt/infra-brain/scripts/vault-sync.sh

# /etc/systemd/system/vault-sync.path   (runs the service when the runner touches the request file)
[Path]
PathModified=/var/lib/infra-brain/vault-sync/request
[Install]
WantedBy=paths.target
```

```bash
sudo install -d -o vault -g vault /var/lib/infra-brain/vault-sync
sudo systemctl daemon-reload && sudo systemctl enable --now vault-sync.path
```

Mount the directory into the runner with a compose override and point it at the files:

```yaml
# docker-compose.override.yml
services:
  runner:
    volumes:
      - /var/lib/infra-brain/vault-sync:/data/vault-sync:rw
```

```bash
# config/runner.env
VAULT_SYNC_TRIGGER=/data/vault-sync/request
VAULT_SYNC_STATUS=/data/vault-sync/status.json
```

Without these two variables nothing changes: the timer syncs every 2 minutes and `vault_sync_status` lists only the conflict copies the runner sees in the vault.

## Dev session at boot (optional)

The Claude Code session that develops this repo runs in tmux on the management VM. This unit starts it at boot, so a power cut does not leave it dead. It continues the last conversation in this directory, or starts a fresh one when there is none; `/clear` stays your call.

```ini
# /etc/systemd/system/claude-dev-tmux.service
[Unit]
After=network-online.target
Wants=network-online.target

[Service]
Type=forking
User=root
Environment=HOME=/root
WorkingDirectory=/opt/infra-brain
ExecStart=/usr/bin/tmux new-session -d -s sesion-claude -c /opt/infra-brain "/root/.local/bin/claude --continue || /root/.local/bin/claude; exec bash -l"
ExecStop=/usr/bin/tmux kill-session -t sesion-claude

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable claude-dev-tmux.service
tmux attach -t sesion-claude
```


## Vault history and sync

The runner keeps a git repository in the vault root (`/opt/infra-brain/vault/.git`, mounted as `/data/vault`). vault-sync only syncs the top folders, so the repository never reaches Nextcloud; hidden files (`.obsidian`, sync databases, temp files) are excluded in `.git/info/exclude`. Each runner write (a note, a batch, a plan's documentation note) is one commit whose author is the chat (`chat claude-code`) or the plan (`plan <id>`); what arrived from Nextcloud in between gets its own `sync:` commit first. Inspect it on the VM with `git -C /opt/infra-brain/vault log --stat`; undo one write with `git -C /opt/infra-brain/vault revert <commit>` and let vault-sync upload it. `VAULT_GIT=false` turns it off. The runner container needs `git` (already in its image for the IaC repo) and write access to the vault root.

## How the vault is treated

| Rule | Why |
|------|-----|
| Hidden files and `*(conflicted copy*)` are ignored by reads | They are Obsidian state, sync databases or conflicts, not notes. |
| Writes use a `.`-prefixed temp file + rename | A sync run never uploads a half-written note. |
| Updates need the note's current sha256 | An edit you made in Obsidian is never overwritten; the AI must re-read and merge. |
| Paths start with their folder (`documentacion/`, `buenas-practicas/`); `.md` and `.canvas` only | No silent prefix: a wrong folder is an explicit error. |
| No git inside the vault | Nextcloud file versions are the undo history. |

## Security checklist

- [ ] `runner` is **not** registered as a tool server and has no published port.
- [ ] `TOOLS_API_KEY`, `RUNNER_READ_KEY` and `RUNNER_API_KEY` are all different, 32+ characters.
- [ ] `MANAGEMENT_ADDRESSES` and `PROTECTED_VMIDS` include the management VM (105).
- [ ] `secrets/` is mode 700 and only the runner mounts it; `ALLOW_PCT_REMOTE=false` until CVE-2026-16658 is fixed in the installed collection.
- [ ] No Open WebUI code execution backend (Jupyter) is attached to the `tools` or `runner` networks.
- [ ] Nothing in compose mounts `/var/run/docker.sock` or `/opt/infra-brain`; Open WebUI mounts neither `iac/` nor `secrets/`.
- [ ] Tool code changes only through git + `docker compose --profile webui up -d --build` (or your profiles) run by you.
