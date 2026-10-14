# infra-brain

AI tools for Open WebUI on a Proxmox home lab: the model reads everything, and every write (doc notes, LXC/VM create, power actions) needs your click in Open WebUI. The AI has no path to its own VM or to this code.

```
Open WebUI ──OpenAPI (read)──▶ tools-server   read-only Proxmox token, vault mounted :ro
    │
    └─ native tool "Infra-Brain Actions"
         dry run ─▶ confirmation dialog ─▶ you click OK
                                   ▼
                              executor          write token scoped to pool ai-managed
```

## Quick path

1. Create the Proxmox pool, user and tokens: [docs/proxmox-setup.md](docs/proxmox-setup.md).
2. Configure env files, start compose and register the tools in Open WebUI: [docs/deploy.md](docs/deploy.md).
3. Ask the model to document the cluster; approve doc writes for that chat.

## Repository layout

| Path | What it is |
|------|------------|
| `tools-server/` | Read API (FastAPI/OpenAPI): `read_guidelines`, `read_docs`, `read_note` (`.md` and `.canvas`, vault-root paths), `get_cluster_overview`, `list_guests`, `get_guest`, `get_task_status`. |
| `executor/` | Write API, internal only: doc notes with per-chat grants, policy-bound LXC/VM create and power actions. |
| `openwebui/` | Native Open WebUI tool that shows the confirmation dialogs and calls the executor. |
| `config/` | `*.env.example` files; real `*.env` files are git-ignored. |
| `docs/` | Proxmox setup and deployment guides. |

## Security model

| Fence | Stops |
|-------|-------|
| No shell, exec or generic file tools | The model running arbitrary commands. |
| Read server holds no write credential | A bug or prompt injection in reads turning into writes. |
| Confirmation dialog built from the executor's dry run, `result is True` only | The model approving itself, or a timeout counting as OK. |
| Write token ACL on `ai-managed` + `NoAccess` on management + `PROTECTED_VMIDS` | Touching the management VM or anything outside the pool. |
| Allowlisted templates/ISOs/storages/bridges and size caps | Raw configs, e.g. attaching another VM's disk. |
| Read-only, non-root containers, no docker socket, no repo mount | The model editing its own tools. |

## Development

Each Python package is independent:

```bash
cd tools-server && uv run pytest -q
cd executor && uv run pytest -q
cd openwebui && uv run pytest -q
```
