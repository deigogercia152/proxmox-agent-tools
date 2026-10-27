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
- `propose_plan(patch=..., revises=X)`: diff unificado sobre el playbook de X en vez del playbook entero; hereda sus ficheros.
- `doc_mode` (`auto`, `create`, `update`, `append_section`) y `doc_on_failure` para la nota del plan.
- Sondas acotadas tras la verificación: `ip` solo lectura (`show`/`list`), `systemctl` solo nombres de unidad, sin `environment`/`delegate_to`/`become_user`.
- Fase de sondeo: las tareas `vars: {ib_probe: true}` con un comando de solo lectura de la allowlist se ejecutan también en el ensayo; cualquier otra marcada así rechaza el plan.
- El resultado del plan incluye `stdout`/`stderr` (truncados a 2000 caracteres y redactados) de las tareas `debug` y de las marcadas con `vars: {ib_show_output: true}` o la etiqueta `ib_show_output`.

### Modo Yolo (nuevo, apagado por defecto)
- `scripts/ib-yolo on --ttl 30m --scope guest-nw,1001 --reason "…"` en la VM 105 lo enciende; `ib-yolo off` lo apaga. TTL máximo 2 h. El runner lee el estado con un montaje de solo lectura: la IA no puede encenderlo.
- `yolo_exec` y `yolo_write_file` (runner: `POST /yolo/exec`, `/yolo/write`) solo para los targets del alcance; los protegidos nunca. Snapshot `yolo-<id>` en el primer uso de cada guest, log de solo anexado y nota `documentacion/cambios/AAAA-MM-DD-yolo-<motivo>.md`.
- Límites que se mantienen: no reiniciar el host, no borrar snapshots ni backups, no tocar el estado ni el log de Yolo.
- El hook aprueba `yolo_*` (el runner decide); `bypassPermissions` sigue desactivado. Instalación en `docs/yolo.md`.

### Ciclo de vida de los LXC
- `create_lxc` acepta `extra_nets`, `features`, `devices`, `timezone`, `nameservers` y `onboot`, validados contra la política. Las listas nuevas `LXC_ALLOWED_FEATURES` y `LXC_ALLOWED_DEVICES` están vacías por defecto: con la configuración actual todo extra se rechaza. `mounts` se rechaza explicando por qué (solo `root@pam`).
- El resultado de `create_lxc` avisa de que no hay contraseña de root y de cómo entrar.
- `enroll_guest(address="auto")` descubre la IP y compara la huella con la del log `vzcreate`; si no coincide, rechaza el alta.

### Roles gestionados
- `ib_access` y `baseline` recargan ssh con `systemctl try-reload-or-restart ssh.service`: ya no fallan en Debian 13 con `ssh.socket`.
- Nuevo rol `ib_dns`: DNS fijos en un guest con DHCP (`supersede` en dhclient, `resolv.conf` inmediato y `.pve-ignore.resolv.conf` en LXC).
- Documentado que los planes pueden usar `{{ ib_management_address }}` (ya existía) en reglas de cortafuegos; escribir la IP sigue prohibido.

### Notas del vault
- El token de `preview_doc_note` guarda el contenido: `create_doc_note(note, token)` y `update_doc_note(note, token)` ya no lo reenvían.
- Lotes: `preview_doc_batch([...])` da un solo token y un resumen por nota; `apply_doc_batch(token)` escribe todo o nada con una aprobación (`POST /docs/batch` en el runner).
- Historial git en la raíz del vault: un commit por escritura, con autor = chat o plan; los cambios llegados de Nextcloud van en su propio commit `sync:`. `VAULT_GIT=false` lo apaga.
- El token lleva un prefijo puesto por el servidor (`doc-clean-`, `doc-review-`, `batch-clean-`, `batch-review-`) según la carpeta y si el contenido parece contener un secreto.

### Lecturas nuevas
- `get_task_log(upid)`: log de una tarea de Proxmox (p. ej. el `vzcreate` con las huellas SSH), redactado.
- `get_guest` incluye las interfaces y sus IP (LXC: API `/lxc/{id}/interfaces`; VM: agente).
- `file_owner` (`stat`), `list_dir` (`ls -lan`) y `user_id` (`id`): dueños y modos, nunca contenido.
- `http_check` admite `scheme=https`, `sni` y `host_header`; nueva `tls_check` (sujeto, emisor, fechas, SAN y verificación). Solo contra direcciones propias del target.
- `list_notes(prefix, details)`: notas sin contenido (ruta, sha256, mtime, tamaño); con `details`, título, frontmatter y enlaces salientes: el índice del vault para la IA.
- `runner_status`, `vault_sync_status` y `vault_sync_now` (runner: `GET /status`, `POST /vault/sync`). Script `scripts/vault-sync.sh` y unidad `vault-sync.path` opcionales (docs/deploy.md).
- **Despliegue:** `file_owner`, `list_dir`, `user_id`, `tls_check` y el nuevo `http_check` corren en el target: hay que reinstalar `ib-diag` aplicando el rol `ib_access` en cada target.

### Mover y archivar notas
- `preview_move_notes([{src, dst}])` → `move_notes(token)` y `preview_archive_notes([...])` → `archive_notes(token)` (runner: `POST /docs/moves/preview` y `/docs/moves`). Todo o nada, un commit, sin borrado.
- Reescribe `[[x]]`, `[[x|alias]]`, `[[x#sec]]`, `![[x]]`, `[[carpeta/x]]` y los `file` de los `.canvas`. Rechaza un destino con el mismo nombre que otra nota. No reescribe enlaces markdown `[texto](x.md)`.
- Un enlace a otro tipo de fichero con el mismo nombre (`[[x.canvas]]` al mover `x.md`) ya no se reescribe.
- Archivar lleva a `documentacion/archivo/AAAA-MM-DD/<ruta original>`, dentro de una carpeta que sí se sincroniza.

### Claude Code
- Skills en `claude/.claude/skills/`: `homelab-docs`, `proxmox-lxc-nuevo`, `runner-gotchas`, `red-invitados` y `diagnostico-arr-stack`.
- Nota de traspaso `documentacion/operacion/sesion-actual.md` en las reglas del agente.
- `docs/engram.md`: diseño de Engram junto a Obsidian (contrastado con Engram 3.5.4) y `scripts/engram-drift.py`, que lista los recuerdos cuya nota de origen cambió.
- Hook `PreToolUse` `claude/.claude/hooks/auto-approve-docs.py`: aprueba sin preguntar las notas de `documentacion/` que el servidor marcó limpias y pregunta por todo lo demás (siempre por `buenas-practicas/`). Registro en `~/.claude/logs/doc-approvals.log`. La imagen instala `python3-minimal`.
- `create_doc_note` y `update_doc_note` salen de la lista `ask` (si estuvieran, Claude Code preguntaría aunque el hook diga `allow`); `preview_doc_batch` pasa a `allow`.

### Herramientas MCP (`infra-actions`)
- `apply_plan` ya no espera al final: vuelve en `PLAN_APPLY_WAIT_SECONDS` (10 s, tope 60) con `status: applying` si el plan sigue en marcha.
- `get_plan(plan_id, status_only=true)` devuelve solo estado, error, `failure` y un resumen de tareas; `fields=[...]` elige campos.
- Nueva `cancel_plan(plan_id)` (pide aprobación).
- `apply_plan` de un plan reemplazado dice qué plan lo sustituyó.
