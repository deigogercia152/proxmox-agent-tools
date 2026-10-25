# mcp-actions

MCP server (streamable HTTP at `/mcp`) that gives Claude Code the write actions of the Open WebUI tool
`openwebui/infra_brain_actions.py`. It is the only MCP server holding the runner write key; the key is
sent to the runner and never returned to the model. Reads stay in `tools-server`.

## Approval model

The human approval is the Claude Code permission prompt. Claude Code settings allow every `preview_*`
and read tool and `ask` for every executing tool.

- `preview_<action>(args)` runs the runner dry run and returns the runner-validated plan (or diff) plus a
  `token`.
- `<action>(same args, token)` executes only when the token exists, has not expired (15 minutes), was not
  used before (any use burns it) and was issued for exactly the same normalized request. It then re-runs
  the dry run and refuses if the plan changed since the preview. A create executes the previewed VMID.
- Plans need no token: `propose_plan` returns the runner report and its `hash`; `apply_plan(plan_id, hash)`
  is refused unless the plan is `checked` and the hash is the runner's. `rollback_plan(plan_id, hash)` takes
  the hash from `preview_rollback_plan`.
- Doc writes: `preview_doc_note` returns the runner diff and whether it is a guidelines change. A guidelines
  write is sent with `confirmed: true`; any other write first creates or refreshes the doc grant of the
  fixed chat id `MCP_CHAT_ID`.

Tokens live in memory: a restart invalidates them (preview again).

## Tools

| Allow (no prompt) | Ask (permission prompt) |
| --- | --- |
| `get_proxmox_policy`, `get_plan`, `propose_plan` | `apply_plan`, `rollback_plan` |
| `preview_create_lxc`, `preview_create_vm` | `create_lxc`, `create_vm` |
| `preview_set_guest_options`, `preview_enroll_guest`, `preview_power_guest` | `set_guest_options`, `enroll_guest`, `power_guest` |
| `preview_doc_note`, `preview_rollback_plan` | `create_doc_note`, `update_doc_note` |

## Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `MCP_ACTIONS_API_KEY` | (required) | Bearer required on `/mcp`; at least 32 characters or the server refuses to start. |
| `RUNNER_URL` | `http://runner:8001` | Runner base URL. |
| `RUNNER_API_KEY` | | Runner write key. |
| `MCP_CHAT_ID` | `claude-code` | Chat id of the doc grant. |
| `DOC_GRANT_HOURS` | `8` | Hours of the doc grant created on a doc write. |
| `RUNNER_TIMEOUT_SECONDS` | `60` | Timeout of a runner call. |
| `PLAN_CHECK_TIMEOUT_SECONDS` | `900` | Max time for a rehearsal. |
| `PLAN_APPLY_TIMEOUT_SECONDS` | `3600` | Max wait for an apply or rollback. |
| `PLAN_POLL_SECONDS` | `5` | Poll interval while a plan applies. |
| `MCP_ALLOWED_HOSTS` | `localhost:*,127.0.0.1:*,mcp-actions:*` | Accepted `Host` headers (DNS-rebinding protection); empty disables the check. |

## Run and test

```sh
uv run pytest -q
MCP_ACTIONS_API_KEY=... RUNNER_API_KEY=... uv run uvicorn app.main:create_app --factory --port 8002
```
