# Engram next to the Obsidian vault

Design for giving the infra agent (Claude Code on the management VM) a working memory with Engram, checked against Engram 3.5.4 (`engram --help`, `engram export`). Nothing here is installed by default: it is a proposal with the pieces it needs.

## Roles

| Store | Holds | Who reads it |
|-------|-------|--------------|
| Obsidian vault | The truth, for people: state, decisions, history, change notes. | You and the AI (`list_notes`, `read_note`). |
| Engram | The AI's short working memory: atomic facts, your preferences and known traps, each pointing at its note. | The AI, at the start of a session and before reopening notes. |

Never in Engram: secrets, or copies of whole notes. A memory is one fact plus a pointer.

## What a memory looks like

Engram's MCP tools (`mem_save`, `mem_search`, `mem_context`, `mem_get_observation`, `mem_update`, `mem_session_summary`) take a `title`, a `type` (`decision`, `discovery`, `config`, `pattern`, …), a `content` and an optional `topic_key` that turns repeated saves into updates of one memory.

```
title:     Backups al storage local
type:      decision
topic_key: homelab/backups/destino
content:   Los backups de Proxmox van al storage `local`, por decisión del usuario.
           fuente: documentacion/operacion/backups.md
           sha256: <the sha256 read_note returned>
```

The `fuente:` line is required for facts about the infrastructure; `sha256:` pins the version the fact came from. Preferences (e.g. "no depender del DNS de Cloudflare", "el reinicio del host lo hace el usuario", "verificar antes de proponer") may have no note, and then no `fuente:`.

Topic keys: `homelab/<area>/<fact>` (`homelab/red/dns`, `homelab/runner/gotchas/nftables`, `homelab/user/preferences`).

## When

- **Start of a session**: `mem_context`, then `mem_search` for the task; open only the notes the results point to (`read_note`), after `list_notes(details=true)` if needed.
- **After closing a change**: save 1–3 facts with their `fuente:` (the change note or the machine sheet).
- **Before a compaction or a stop**: `mem_session_summary`, plus `documentacion/operacion/sesion-actual.md` in the vault (skill `homelab-docs`).

## Keeping them in step

`scripts/engram-drift.py` reads an `engram export` and lists the memories whose `fuente:` note changed (sha256 differs), disappeared (moved or archived) or was modified after the memory (when no sha256 was saved). It is read-only. Weekly on the management VM:

```bash
engram export /tmp/engram.json --project homelab
/opt/infra-brain/scripts/engram-drift.py /tmp/engram.json --vault /opt/infra-brain/vault
```

Then update (`mem_update`) or drop what it lists. Marking memories automatically is left out on purpose: deciding that a fact is stale is a review, not a hash comparison.

## Wiring it into the Claude container (to do, your decision)

Engram runs as a stdio MCP server: `engram mcp --tools=agent --project homelab`. The `claude` image has no Engram binary, and adding one means pinning a release and its checksum in `claude/Dockerfile` and a volume for its database. With that, `.mcp.json` gets:

```json
"engram": { "type": "stdio", "command": "engram", "args": ["mcp", "--tools=agent", "--project", "homelab"] }
```

and `settings.json` allows `mcp__engram__mem_search`, `mcp__engram__mem_context`, `mcp__engram__mem_get_observation`, `mcp__engram__mem_save` and `mcp__engram__mem_session_summary` (no delete tools). Engram's data stays on the management VM; it never goes to the vault or to Nextcloud.

## Index instead of `_index.json`

The brief proposed a job writing `documentacion/_index.json`. `list_notes(prefix, details=true)` returns the same index live (path, sha256, mtime, size, title, `tipo`, `estado`, `fecha`, `maquinas`, `tags`, outgoing links), so there is no generated file to keep in step or to collide with Nextcloud. The Dataview Historial (`TABLE fecha, estado FROM "documentacion/cambios" WHERE contains(maquinas, this.vmid)`) is answered the same way: `list_notes("documentacion/cambios", details=true)` and filter by `maquinas`. `resolve_dataview` was not built.
