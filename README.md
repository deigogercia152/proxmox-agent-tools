# infra-brain

AI tools for Open WebUI on a Proxmox home lab: the model reads everything, and every write (doc notes, LXC/VM create, power actions) needs your click in Open WebUI. The AI has no path to its own VM or to this code.

```
Open WebUI ──OpenAPI (read)──▶ tools-server   read-only Proxmox token, vault mounted :ro
    │
    └─ native tool "Infra-Brain Actions"
         dry run ─▶ confirmation dialog ─▶ you click OK
                                   ▼
                              runner            write token, SSH keys (only here)
tools-server ──read key──▶ runner /catalog     closed list of diagnostics over SSH as `diag`
```

## Quick path

1. Create the Proxmox pool, user and tokens: [docs/proxmox-setup.md](docs/proxmox-setup.md).
2. Generate the runner keys, write `iac/inventory.yml` and bootstrap the targets: [docs/bootstrap.md](docs/bootstrap.md).
3. Configure env files, start compose and register the tools in Open WebUI: [docs/deploy.md](docs/deploy.md).
4. Ask the model to document the server ([docs/doc-scan.md](docs/doc-scan.md)); approve doc writes for that chat.
5. Changes to machines go through Ansible plans you approve on their real rehearsal: [docs/plans.md](docs/plans.md).
6. New guests: clone a cloud-init template and enroll it from the chat: [docs/new-guest.md](docs/new-guest.md).
7. Optional, proof of concept: drive the same tools from Claude Code with Remote Control (phone): [docs/claude-code.md](docs/claude-code.md).

Run every test suite with `scripts/test-all.sh` (Linux) or `.\scripts\test-all.ps1` (Windows); extra arguments go to pytest.

## Repository layout

| Path | What it is |
|------|------------|
| `tools-server/` | Read API (FastAPI/OpenAPI): `read_guidelines`, `read_docs`, `read_note` (`.md` and `.canvas`, vault-root paths), `get_cluster_overview`, `list_guests`, `get_guest`, `get_task_status`, and diagnostics forwarded to the runner: `list_targets`, `logs`, `docker_logs`, `service_status`, `docker_ps`, `docker_inspect`, `disk_usage`, `memory`, `zpool_status`, `smart`, `listening_ports`, `http_check`, `read_file`, `services`, `compose_projects`, `os_info`, `network`, `dns_lookup`, `egress_check`, `apt_status`, `qbit_torrents`, and `scan_target` (all of them for one machine, see [docs/doc-scan.md](docs/doc-scan.md)); plus `image_tags` and `image_digest` (Docker Hub and ghcr.io, anonymous). |
| `runner/` | Internal only, the one component with credentials: diagnostics catalog (`ib-diag`), doc notes, policy-bound guest actions (create from a cloud-init template or ISO, options, power), enrollment of new guests, and Ansible plans. See [ADR 0001](docs/adr/0001-ansible-runner.md) and [ADR 0002](docs/adr/0002-natural-language-management.md). |
| `openwebui/` | Native Open WebUI tool that shows the confirmation dialogs and calls the runner: doc writes, `create_lxc`, `create_vm`, `power_guest`, `propose_plan`, `apply_plan`, `get_plan`. |
| `litellm/` | Config of the LiteLLM proxy between Open WebUI and Anthropic: native API with prompt caching. See [docs/llm-proxy.md](docs/llm-proxy.md). |
| `mcp-actions/` | MCP server for Claude Code with the same writes as the native tool: `preview_*` dry runs and token-bound executing tools approved in Claude Code's permission prompt. tools-server serves the reads over MCP at `/mcp`. See [docs/claude-code.md](docs/claude-code.md). |
| `claude/` | Claude Code workspace (`.mcp.json`, permissions, `CLAUDE.md`) and the image of the optional `claude` container. |
| `tool-sync/` | One-shot container run on every `docker compose up`: installs or updates the `openwebui/` tool in Open WebUI through its API, keeping its Valves. |
| `ansible/` | The bootstrap you run by hand for machines installed by hand, and the managed roles plans can apply (`ib_access`, `baseline`). See [docs/bootstrap.md](docs/bootstrap.md), [docs/identities.md](docs/identities.md) and [docs/new-guest.md](docs/new-guest.md). |
| `config/` | `*.env.example` files; real `*.env` files are git-ignored. |
| `docs/` | Proxmox setup, deployment, bootstrap and [Ansible plans](docs/plans.md). |

## Security model

| Fence | Stops |
|-------|-------|
| No shell, exec or generic file tools; diagnostics are a closed catalog validated again on each target by the `ib-diag` forced command | The model running arbitrary commands. |
| `read_file` denylist, env stripped from `docker inspect`, redaction of all output | Secrets reaching the model. |
| Read server holds no write credential | A bug or prompt injection in reads turning into writes. |
| Confirmation dialog built from the runner's dry run, `result is True` only | The model approving itself, or a timeout counting as OK. |
| Write token ACL on `ai-managed` + `NoAccess` on management + `PROTECTED_VMIDS` | Touching the management VM or anything outside the pool. |
| Allowlisted templates/ISOs/storages/bridges and size caps | Raw configs, e.g. attaching another VM's disk. |
| Plans: pre-check filter, frozen bundle, approval bound to its hash, dialog from the real rehearsal | Code running on the runner during `--check`, or applying something other than what you saw. |
| Read-only, non-root containers, no docker socket, no repo mount | The model editing its own tools. |

## Development

Each Python package is independent:

```bash
cd tools-server && uv run pytest -q
cd runner && uv run pytest -q
cd openwebui && uv run pytest -q
cd tool-sync && uv run pytest -q
cd mcp-actions && uv run pytest -q
```
