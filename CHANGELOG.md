# Cambios

Formato: una entrada por cambio visible para quien opera el runner. Lo más nuevo, arriba.

## Sin publicar (rama `feat/claude-unrestricted`)

### Planes
- `ansible-playbook` corre en su propio grupo de procesos: al vencer un plazo o al cancelar se mata con sus `ssh`, y el plan termina `failed` con `failure: timeout` o `cancelled` sin reiniciar el runner.
- Plazos configurables: `PLAN_APPLY_TIMEOUT_SECONDS` (3600), `PLAN_CHECK_TIMEOUT_SECONDS` (900) y `PLAN_TASK_TIMEOUT_SECONDS` (600, `task_timeout` de Ansible).
- SSH de Ansible con `ServerAliveInterval=15`, `ServerAliveCountMax=4`, `ConnectTimeout=10` y `ControlPersist=30s`.
- `POST /plans/<id>/cancel`: mata un apply en curso o invalida un plan ensayado.
- Bloqueo por target: un plan colgado en `guest-nw` ya no bloquea uno en `media`. Un plan de host sigue esperando a todos. `GET /plans/active` lista los planes en curso y sus targets.
- `apply` rechaza un plan reemplazado (dice qué plan lo sustituyó) y un ensayo de más de `PLAN_MAX_AGE_HOURS` (24); el informe marca el plan como antiguo.
- Aviso en el informe si el playbook toca nftables, iptables, ufw o firewalld.
- El resultado del plan incluye `stdout`/`stderr` (truncados a 2000 caracteres y redactados) de las tareas `debug` y de las marcadas con `vars: {ib_show_output: true}` o la etiqueta `ib_show_output`.

### Notas del vault
- El token de `preview_doc_note` guarda el contenido: `create_doc_note(note, token)` y `update_doc_note(note, token)` ya no lo reenvían.
- Lotes: `preview_doc_batch([...])` da un solo token y un resumen por nota; `apply_doc_batch(token)` escribe todo o nada con una aprobación (`POST /docs/batch` en el runner).
- Historial git en la raíz del vault: un commit por escritura, con autor = chat o plan; los cambios llegados de Nextcloud van en su propio commit `sync:`. `VAULT_GIT=false` lo apaga.
- El token lleva un prefijo puesto por el servidor (`doc-clean-`, `doc-review-`, `batch-clean-`, `batch-review-`) según la carpeta y si el contenido parece contener un secreto.

### Claude Code
- Hook `PreToolUse` `claude/.claude/hooks/auto-approve-docs.py`: aprueba sin preguntar las notas de `documentacion/` que el servidor marcó limpias y pregunta por todo lo demás (siempre por `buenas-practicas/`). Registro en `~/.claude/logs/doc-approvals.log`. La imagen instala `python3-minimal`.
- `create_doc_note` y `update_doc_note` salen de la lista `ask` (si estuvieran, Claude Code preguntaría aunque el hook diga `allow`); `preview_doc_batch` pasa a `allow`.

### Herramientas MCP (`infra-actions`)
- `apply_plan` ya no espera al final: vuelve en `PLAN_APPLY_WAIT_SECONDS` (10 s, tope 60) con `status: applying` si el plan sigue en marcha.
- `get_plan(plan_id, status_only=true)` devuelve solo estado, error, `failure` y un resumen de tareas; `fields=[...]` elige campos.
- Nueva `cancel_plan(plan_id)` (pide aprobación).
- `apply_plan` de un plan reemplazado dice qué plan lo sustituyó.
