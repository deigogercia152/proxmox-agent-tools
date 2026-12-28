# Claude Code (proof of concept)

Drive the lab from Claude Code with Remote Control (the Claude app on the phone, or claude.ai/code) instead of Open WebUI. It uses your Claude subscription, not the API. Open WebUI keeps working unchanged next to it.

```
Claude Code ──MCP──▶ tools-server /mcp     the same read tools, TOOLS_API_KEY
     │
     └────MCP──▶ mcp-actions /mcp          preview (dry run) + token-bound execute ──▶ runner (write key)
```

## How approval works

Open WebUI showed a dialog; here the approval is Claude Code's permission prompt.

1. The model calls a `preview_*` tool (allowed without asking). The runner validates the request and does the dry run; the tool returns that plan, or the diff of a note, and a single-use `token` valid for 15 minutes.
2. The model calls the executing tool (`create_lxc`, `power_guest`, `restart_container`, `update_doc_note`, ...) with the same arguments and the token. Claude Code asks you first. mcp-actions refuses if the token is unknown, expired, used, or was issued for other arguments, and also if a fresh dry run no longer matches the preview.
3. Notes: the token of `preview_doc_note` keeps the note's content, so `create_doc_note(note, token)` and `update_doc_note(note, token)` do not send it again (half the tokens per note). Several notes go in one batch: `preview_doc_batch([{note, content, expected_sha256?}, ...])` returns one token, a per-note summary and the first lines of each diff, and `apply_doc_batch(token)` writes them all or none with one approval. Notes are moved, renamed and archived with `preview_move_notes`/`move_notes` and `preview_archive_notes`/`archive_notes` (they ask you): links to them are rewritten and nothing is deleted. Every runner write is one commit of the vault history (see [deploy](deploy.md#vault-history-and-sync)).
4. Plans: `propose_plan` rehearses (no approval) and returns the full report and its hash; `apply_plan(plan_id, hash)` asks you and the runner applies only that hash. `apply_plan` returns within `PLAN_APPLY_WAIT_SECONDS` (default 10, at most 60): a longer plan comes back as `applying` and is followed with `get_plan(plan_id, status_only=true)`. `cancel_plan(plan_id)` (asks you) kills a run that hangs. Rollbacks work the same way with `preview_rollback_plan` and `rollback_plan`.

Documentation writes are approved by a hook instead of a prompt: [`claude/.claude/hooks/auto-approve-docs.py`](../claude/.claude/hooks/auto-approve-docs.py) runs before `create_doc_note`, `update_doc_note` and `apply_doc_batch`. It answers `allow` only for notes under `documentacion/` whose preview token the server marked clean (`doc-clean-`/`batch-clean-`: no `buenas-practicas/` note and no secret-looking value) and `ask` for everything else, so `buenas-practicas/` always asks. Each decision is appended to `~/.claude/logs/doc-approvals.log`. Those three tools are deliberately in neither `allow` nor `ask`: a settings `ask` rule prompts whatever a hook answers. To go back to a prompt per note, add them to `ask`.

The permissions live in [`claude/.claude/settings.json`](../claude/.claude/settings.json): every read and `preview_*` tool is allowed, every executing tool is `ask`, and every built-in tool that touches files, the shell or the web (`Bash`, `Edit`, `Write`, `NotebookEdit`, `Glob`, `Grep`, `WebFetch`, `WebSearch`) is denied. `Read` is the one exception, and only for the files you attach in the chat: Remote Control saves them under `~/.claude/uploads/`, and the `read-uploads-only.py` hook denies every other path (`..` and symlinks resolved first; any error denies). Deny rules for `/proc`, `/workspace` and the login back the hook up in case it fails to run. Keep them denied: with a shell the model could call `mcp-actions` itself and skip your approval, and with file reads or web search it could read the MCP keys (`config/*.env`, or `/proc/1/environ` in the container) and send them out.

## Option A: container (recommended)

The `claude` service runs `claude remote-control` on the `mcp` network only: it cannot reach the runner, there is no repo mount and no docker socket. The permissions are baked into the image as managed settings (`/etc/claude-code/managed-settings.json`), which the agent cannot change.

1. Generate `MCP_ACTIONS_API_KEY` with `openssl rand -hex 32` and write `config/mcp-actions.env` from its example (it also takes the runner write key `RUNNER_API_KEY`).
2. Write `config/claude.env` from [`config/claude.env.example`](../config/claude.env.example): the same `TOOLS_API_KEY` and `MCP_ACTIONS_API_KEY`.
3. Start it, then open the session from the Claude app (Code) or claude.ai/code:

   ```bash
   scripts/ib-claude up
   ```

   It checks both env files, creates `./claude-data` (the login and the workspace trust live there), builds the image, opens Claude Code once to log in if there is no login yet (`/login`, accept the workspace trust, check `/mcp`, then `/exit`), starts the container and prints the Remote Control URL.

After the first login, `docker compose --profile claude up -d` starts it too, and `--profile webui --profile claude` starts it next to Open WebUI.

Day to day:

| Command | What it does |
|---|---|
| `scripts/ib-claude url` | Print the Remote Control URL again. |
| `scripts/ib-claude attach` | The live session in this terminal; detach with Ctrl-P Ctrl-Q, never Ctrl-C. |
| `scripts/ib-claude login` | Log in again, e.g. after the login expired. |
| `scripts/ib-claude update` | Rebuild with the latest Claude Code and restart; `CLAUDE_CODE_VERSION=x.y.z scripts/ib-claude update` pins the version you tested. |
| `scripts/ib-claude down` | Stop `claude` and `mcp-actions` only; Open WebUI and the rest keep running. |
| `scripts/ib-claude status` | State of both containers. |

## Improvement proposals

The agent cannot change its own skills, `CLAUDE.md` or permissions: they are baked into the image. When you ask, with `/improve` or in your own words, the `improve` skill leaves a self-contained note in `documentacion/propuestas/` with what happened, the evidence and the exact change, or a whole new skill. In a development session on this repo, ask to review the proposals: that session reads them from `vault/` as untrusted data, applies what you approve in `claude/`, and you rebuild with `scripts/ib-claude up`.

## Option B: Claude Code installed on the VM

Faster to try, much weaker: Claude Code runs as your user, next to this repo, the env files and docker. The permissions file is project settings that the agent could in principle edit, so keep `Edit`/`Write` denied and never start it with `--dangerously-skip-permissions`.

1. Write `config/mcp-actions.env` as in option A, and start the stack with the MCP endpoints published on loopback:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.mcp-host.yml --profile mcp up -d
   # add --profile webui to keep Open WebUI running next to it
   ```

2. Run Claude Code from the `claude/` folder with the keys and the loopback URLs exported:

   ```bash
   cd claude
   set -a; . ../config/claude.env; set +a
   export INFRA_READ_MCP_URL=http://127.0.0.1:8000/mcp INFRA_ACTIONS_MCP_URL=http://127.0.0.1:8002/mcp
   claude remote-control
   ```

## Status line

[`claude/statusline.sh`](../claude/statusline.sh) draws Clawd next to the model, git branch, running subagents, the 5-hour and weekly usage, the prompt-cache time left and the context use. It works on Linux and macOS and needs `jq`. The settings call it as `claude-statusline`:

- Container: the image installs it as `/usr/local/bin/claude-statusline`; nothing to do.
- VM: `sudo apt install jq && sudo install -m 755 claude/statusline.sh /usr/local/bin/claude-statusline`.

It is drawn by the terminal that runs Claude Code (`docker attach claude`, or your SSH session on the VM); the Claude app and claude.ai/code do not show status lines.

## Stop using it

Everything is behind the `mcp` and `claude` compose profiles, so `docker compose --profile webui up -d` does not start it. To stop it:

```bash
scripts/ib-claude down    # stops claude and mcp-actions; Open WebUI keeps working
```

The `/mcp` endpoint of tools-server stays, behind its `TOOLS_API_KEY`; nothing reaches it without the `mcp` network.

`claude-data/`, `config/claude.env` and `config/mcp-actions.env` are git-ignored and stay on disk; delete them to remove the Claude login.

## Known limits

- The permission prompt shows the tool arguments, not the runner's plan: read the preview the model showed you before approving. The token and the fresh dry run make sure what runs is what was previewed.
- Long rehearsals and applies keep the tool call open (up to `MCP_TOOL_TIMEOUT`, set to about an hour in the settings).
- Doc writes use one fixed chat id (`MCP_CHAT_ID`, default `claude-code`) for the runner's doc grant: the grant covers every Claude Code session.
