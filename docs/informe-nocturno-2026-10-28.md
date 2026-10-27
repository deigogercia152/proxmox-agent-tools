# Informe nocturno: runner Infra-Brain y flujo con la IA

**Rama:** `feat/claude-unrestricted` (partía de `f9ccd54`, igual que `feat/claude-code-mcp`). No hay push. **No se ha tocado producción:** ni Proxmox, ni los guests, ni el vault real. Todo está probado con dobles (vaults temporales, inventarios falsos, un `ansible-playbook` y un `nextcloudcmd` simulados).

**Tests:** `scripts/test-all.sh` pasa en las 6 suites, con 714 tests: runner 455, tools-server 117, openwebui 38, tool-sync 9, mcp-actions 81 y claude 14. Al empezar había 5 suites en verde; `claude/` es nueva. Detalle de cada cambio en [CHANGELOG.md](../CHANGELOG.md).

## Resumen en una línea por prioridad

| Prioridad | Estado |
|---|---|
| P0 `apply_plan` asíncrono, timeouts, `cancel_plan`, bloqueo por target | Hecho y probado (incluye matar un árbol de procesos real) |
| P0 contenido guardado en el token, `apply_doc_batch`, git en el vault | Hecho y probado (30 notas = 1 preview + 1 aprobación + 1 commit) |
| P0 hook de auto-aprobación | Hecho y probado (lo ejecuto como lo ejecuta Claude Code) |
| P1 lecturas nuevas | Hechas; las que corren en el target exigen reinstalar `ib-diag` |
| P1 invalidar planes reemplazados | Hecho |
| P1 `status_only`, salida de tareas | Hecho |
| P1 `move_notes` / `archive_notes` | Hecho, con un vault de prueba |
| P2 `create_lxc` ampliado y `enroll` automático | Hecho, pero **con la política actual se rechaza todo extra**: ampliarla es decisión tuya |
| P2 fase de sondeo, `ib_access` con socket, `ib_dns` | Hecho |
| P2 modo Yolo | Hecho, apagado mientras no lo instales |
| P3 skills, índice, Engram | Skills hechas; índice en vivo con `list_notes`; Engram diseñado, sin instalar |

## Qué está hecho y probado

### Planes (`09bbac7`, `4d1a3b7`, `d27f05f`, `c169495`)
- **Lo que pasó con el plan `30a24915ec413a27` ya no bloquea el runner.** `ansible-playbook` corre en su propio grupo de procesos: al vencer `PLAN_APPLY_TIMEOUT_SECONDS` (3600) o `PLAN_TASK_TIMEOUT_SECONDS` (600, el `task_timeout` de Ansible) se mata junto con sus `ssh`, y el plan acaba `failed` con `failure: timeout`. El SSH lleva `ServerAliveInterval=15`, `ServerAliveCountMax=4`, `ConnectTimeout=10` y `ControlPersist=30s`, así que una sesión que el cortafuegos corta falla en un minuto aproximadamente.
- `cancel_plan(id)` mata el apply en curso (`cancelled`), o invalida un plan ensayado.
- **Bloqueo por target:** un plan en `guest-nw` no frena uno en `media`. Un plan de host sigue esperando a todos.
- `apply_plan` vuelve en `PLAN_APPLY_WAIT_SECONDS` (10 s, tope 60) con `status: applying` si el plan sigue en marcha; ninguna llamada se acerca a los 300 s.
- `get_plan(id, status_only=true)` devuelve unos cientos de bytes en vez de 15 KB; `fields=[...]` elige campos.
- Se rechaza el apply de un plan reemplazado (el mensaje nombra el plan que lo sustituye) y el de un ensayo de más de `PLAN_MAX_AGE_HOURS` (24). El informe lo marca como «Old plan».
- El informe avisa si el playbook toca nftables, iptables, ufw o firewalld.
- La salida de las tareas `debug` y de las marcadas aparece truncada y redactada.
- `propose_plan(patch=…, revises=X)`: un diff unificado en vez del playbook entero, que hereda los ficheros de X.
- `doc_mode` (`auto`, `create`, `update` o `append_section`) y `doc_on_failure`.
- **Fase de sondeo:** `vars: {ib_probe: true}` en un `command` de solo lectura de la allowlist hace que se ejecute también en el ensayo. Cualquier otro comando marcado así rechaza el plan.

### Notas del vault (`ebcfe24`, `d9768ec`)
- El token del preview guarda el contenido: `create_doc_note(note, token)` y `update_doc_note(note, token)` ya no lo reenvían.
- `preview_doc_batch([...])` → `apply_doc_batch(token)`: hasta 100 notas, todo o nada, con un commit.
- **Historial git en la raíz del vault**, con un commit por escritura y autor `chat claude-code` o `plan <id>`. Los cambios llegados de Nextcloud se guardan antes en su propio commit `sync:`. Para deshacer una escritura: `git -C /opt/infra-brain/vault revert <commit>`.
- `move_notes` y `archive_notes` reescriben `[[x]]`, `[[x|alias]]`, `[[x#sec]]`, `![[x]]`, `[[carpeta/x]]` y los `file` de los `.canvas`. Rechazan los nombres ambiguos y no borran nada.

### Aprobaciones (`f6449e4`)
- Hook `claude/.claude/hooks/auto-approve-docs.py`: `allow` para notas de `documentacion/` cuyo token el servidor marcó limpio (prefijo `doc-clean-`/`batch-clean-`: sin `buenas-practicas/` y sin valores con pinta de secreto). Para todo lo demás, `ask`. Cada decisión queda en `~/.claude/logs/doc-approvals.log`.
- **Formato del hook comprobado en la documentación actual** (code.claude.com/docs/en/hooks). Hallazgo clave: «Deny and ask rules are still evaluated regardless of what the hook returns». Por eso `create_doc_note` y `update_doc_note` **salen de la lista `ask`**: si siguieran en ella, Claude Code preguntaría aunque el hook diga `allow`.

### Lecturas (`6fc02c4`)
- `get_task_log(upid)`, interfaces e IP en `get_guest`, y `list_notes(prefix, details)`, que con `details` da el índice del vault.
- `file_owner`, `list_dir`, `user_id`, `tls_check` y `http_check` con `scheme`/`sni`/`host_header`.
- `runner_status`, `vault_sync_status` y `vault_sync_now`.

### LXC y roles (`878b366`, `4f5f793`)
- `create_lxc` con `extra_nets`, `features`, `devices`, `timezone`, `nameservers` y `onboot`, validados contra la política. Avisa de que no hay contraseña de root y de cómo entrar.
- `enroll_guest(address="auto")` descubre la IP y **rechaza** una huella que no esté en el log `vzcreate`.
- Handlers `Reload ssh` → `systemctl try-reload-or-restart ssh.service`, en `ib_access` y en `baseline`.
- Rol nuevo `ib_dns` (`supersede` en dhclient y `.pve-ignore.resolv.conf`). Lo ejecuté en local en modo `--check`: valida los servidores y se para con su mensaje si no hay dhclient.

### Yolo (`3068adf`)
- `scripts/ib-yolo on|off|status` en la 105. El runner lee el estado por un montaje de **solo lectura**, y no hay ninguna ruta HTTP ni herramienta MCP que lo encienda. Un estado de más de 2 h editado a mano se ignora.
- `yolo_exec` y `yolo_write_file` solo actúan sobre los targets del alcance, nunca sobre los protegidos.
- Snapshot `yolo-<id>` la primera vez que se toca cada guest, log de solo anexado y nota en `documentacion/cambios/`.
- Límites que se mantienen: reiniciar el host, borrar snapshots o backups y tocar los ficheros de Yolo.
- Detalle en [docs/yolo.md](yolo.md).

### Claude Code y memoria (`2e10a3c`)
- Cinco skills en `claude/.claude/skills/`. La nota de traspaso `sesion-actual.md` está en las reglas del agente.
- [docs/engram.md](engram.md), contrastado con **Engram 3.5.4**: servidor MCP por stdio (`engram mcp --tools=agent --project …`), `engram export` a JSON con `observations[]`. Incluye `scripts/engram-drift.py`, que lista los recuerdos cuya nota de origen cambió, se movió o se archivó.

## Dónde el código no encajaba con el encargo (manda el código)

| Encargo | Realidad | Qué hice |
|---|---|---|
| `apply_plan` «se cuelga y bloquea todo» | El runner **ya** aplicaba en segundo plano. El corte de 300 s venía de que `mcp-actions` esperaba hasta 3600 s, y el bloqueo de que `subprocess.run(timeout)` no mataba los `ssh` hijos | Arreglé las dos causas |
| `archive_notes` a `archivo/AAAA-MM-DD/` | `vault-sync` solo sincroniza `documentacion/` y `buenas-practicas/`: un `archivo/` en la raíz nunca llegaría a Nextcloud | Archivo en `documentacion/archivo/AAAA-MM-DD/<ruta original>` |
| Variable `{{ ib_management_ip }}` | Ya existía como `ib_management_address`, la pone el runner y los planes no pueden redefinirla | La documenté y fijé con un test que se puede referenciar pero no escribir la IP |
| `ib_show_output: true` en la tarea | Ansible rechaza claves desconocidas en una tarea | `vars: {ib_show_output: true}` o etiqueta `ib_show_output`; igual con `ib_probe` |
| «La nota del plan solo se crea si no existe» | El código ya la actualizaba si existía al ensayar (con su sha) | Lo mantuve como `doc_mode: auto` y añadí los demás modos |
| Leer `buenas-practicas/documentacion.md` | No está en la conversación exportada (sí `runner-infra-brain-lecciones.md`) y el vault real estaba vetado | Las skills mandan leerla en tiempo de ejecución |
| `_index.json` generado | `list_notes(details=true)` da lo mismo en vivo, sin fichero que mantener ni que choque con Nextcloud | No generé el fichero; tampoco `resolve_dataview` |
| `mounts` en `create_lxc` | Proxmox solo deja poner *bind mounts* a `root@pam`, no a un token | Se rechaza explicando cómo hacerlo (plan de host) |
| Documentación en español | Los `docs/` del repo están en inglés | `CHANGELOG`, este informe y las skills en español; los `docs/` técnicos, en inglés para no mezclar idiomas dentro de la carpeta |

## Qué está a medias o no se ha hecho
- **Nada se ha ejecutado contra Ansible, Proxmox ni Nextcloud reales**, ni se han construido las imágenes Docker. El primer despliegue es la prueba de verdad. Puntos a vigilar:
  - que `try-reload-or-restart` funcione en tus guests;
  - que `openssl s_client` y `stat` estén en los targets;
  - que el token de Proxmox pueda poner `features` y `devN` (puede que solo root pueda; el error llegaría tal cual);
  - el formato real del log `vzcreate`: busco `SHA256:…`.
- `vault_revert(commit)` no existe como herramienta: hoy se deshace con `git revert` en la 105 (documentado).
- `move_notes` no reescribe enlaces markdown `[texto](x.md)`.
- `ib_dns` solo sabe tratar dhclient; si un guest usa systemd-networkd, se para con un mensaje.
- Yolo: «no enviar secretos fuera» es una regla para la IA, no algo que el runner pueda comprobar. Los límites se aplican por patrón sobre el texto del comando: son una valla, no un sandbox.
- Engram no está metido en la imagen `claude` (hay que fijar versión y checksum del binario).
- `overview.canvas` (generarlo o retirarlo) y el plugin Tasks para `pendientes.md`: no hice nada, porque son decisiones tuyas.
- El documento de trabajo `odd/tasks/nightly-runner-improvements.md` está ignorado por el `.gitignore` del repo (`*odd`): vive solo en tu Mac y en Engram.

## Decisiones que necesito de ti
1. **Ampliar la política de creación** para que crear guest-nw sea «1 llamada + 1 plan»: añadir `vmbr2` a `ALLOWED_BRIDGES`, `LXC_ALLOWED_FEATURES=nesting` y `LXC_ALLOWED_DEVICES=/dev/net/tun,/dev/dri/renderD128`. Ahora mismo están vacías y todo extra se rechaza.
2. **Auto-aprobación de notas:** ¿te vale el criterio «`documentacion/` y sin pinta de secreto»? Mover y archivar **siguen preguntando**. Para volver a una pregunta por nota, añade las tres herramientas a `ask`.
3. **Yolo:** ¿lo quieres instalado? Si lo instalas, el hook deja pasar `yolo_exec` y `yolo_write_file` sin preguntar mientras esté encendido para ese target. Si prefieres confirmar cada comando incluso en Yolo, añádelas a `ask`.
4. **`PLAN_APPLY_WAIT_SECONDS=10`**: el encargo decía «devolver enseguida». Con 10 s, un plan corto se resuelve en una llamada. Con 0 vuelve siempre al instante.
5. **`PLAN_MAX_AGE_HOURS=24`:** ¿es buena edad máxima para un ensayo?
6. **Git en la raíz del vault** (`VAULT_GIT=true` por defecto): si `vault-sync` usara alguna vez `-h` (ficheros ocultos) habría que revisarlo. Hoy no lo usa.
7. **Un plan de host bloquea todos los targets.** Es lo más seguro, pero puedes preferir que solo bloquee los guests que toca.
8. Engram en la imagen `claude`, y qué hacer con `overview.canvas` y con el plugin Tasks.

## Cómo desplegarlo (en la VM 105)

1. **Código**
   ```bash
   cd /opt/infra-brain && git fetch && git checkout feat/claude-unrestricted && git pull
   ```
2. **Imágenes.** Los ajustes de Claude Code van dentro de la imagen `claude` (managed settings), así que hay que reconstruirla:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.override.yml --profile claude build runner tools-server mcp-actions claude
   docker compose -f docker-compose.yml -f docker-compose.override.yml --profile claude up -d
   ```
   Con Claude Code instalado en la VM (opción B), el hook y las skills ya están en `claude/.claude/` al hacer el `checkout`.
3. **Configuración opcional** en `config/runner.env`:
   - los plazos (`PLAN_*`);
   - `LXC_ALLOWED_FEATURES` y `LXC_ALLOWED_DEVICES` (decisión 1);
   - `VAULT_SYNC_TRIGGER` y `VAULT_SYNC_STATUS` (ver `docs/deploy.md`, «Sync status and sync on demand»);
   - `YOLO_STATE_FILE` y `YOLO_LOG_FILE` (ver `docs/yolo.md`).

   En `config/mcp-actions.env`, `PLAN_APPLY_WAIT_SECONDS`.
4. **Reinstalar `ib-diag` en cada target.** Las lecturas `file_owner`, `list_dir`, `user_id`, `tls_check` y el `http_check` nuevo se ejecutan en el target. Basta un plan que aplique el rol `ib_access` (con su `ib_identity`) a todos.
5. **Comprobación rápida** desde Claude Code:
   - `runner_status`, que debe dar versión, cero planes activos y `vault_history`;
   - `list_notes("documentacion", details=true)`;
   - un `preview_doc_batch` de dos notas de prueba y `apply_doc_batch`, que debe aprobarse solo y dejar un commit;
   - un plan pequeño: `apply_plan` debe volver en segundos.
6. **Vuelta atrás:**
   ```bash
   git checkout f9ccd54
   ```
   y reconstruir. El `.git` del vault puede quedarse, o se apaga con `VAULT_GIT=false`.

## Verificación independiente
Un verificador independiente revisó `f9ccd54..2e10a3c` por áreas de riesgo y ejecutó todas las suites en una copia aparte. Las aprobaciones (tokens, hook y `settings.json`), la activación de Yolo, los cerrojos y cancelaciones y la compatibilidad con Open WebUI pasaron. Encontró tres defectos causados por el cambio, corregidos en `4ad…` (el commit siguiente a este informe) con un test que reproduce cada uno:

1. **Grave:** la allowlist de sondas aceptaba `ip route del default` o `ip addr add …`. Como `propose_plan` no pide aprobación, eso se habría ejecutado en el ensayo sin que tú aprobaras nada. Ahora `ip` solo admite `show`/`list`, `systemctl` solo nombres de unidad, y una sonda no puede cambiar `environment`, `delegate_to` ni `become_user`.
2. Mover `foo.md` reescribía también un enlace a `foo.canvas`. Ahora solo cambian los enlaces sin extensión o con la misma extensión que la nota movida.
3. Un estado de Yolo con `started_at` en el futuro saltaba el tope de 2 h. Solo puede escribirlo `ib-yolo`, pero ahora también se ignora.

Avisos que dejo anotados, sin corregir:
- Un `debug` muestra en el ensayo lo que antes solo salía en los `fail`. La redacción es de mejor esfuerzo.
- Un plan `cancelled` a medias no se puede revertir con `rollback_plan`, aunque se tomaran snapshots (los hay; se restauran a mano).
- `rollback` no respeta el cerrojo por target (ya pasaba antes).
- Si una tarea normal se llama igual que una sonda, el informe la muestra como sonda.
- Si añades otra carpeta a `VAULT_FOLDERS`, el hook aprobaría un lote limpio en ella sin preguntar, aunque las notas sueltas ahí sí preguntan.
