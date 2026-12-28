---
name: runner-gotchas
description: Trampas conocidas del runner Infra-Brain y cómo evitarlas. Consultar antes de proponer un plan o cuando una herramienta del runner se comporte de forma inesperada.
---

# Runner: trampas conocidas

Resumen accionable de `documentacion/operacion/runner-infra-brain-lecciones.md` (léela si hay dudas).

## Planes
- [ ] `apply_plan` vuelve enseguida: si sigue `applying`, consulta `get_plan(id, status_only=true)` cada ~30 s. Nunca el informe entero en bucle.
- [ ] Colgado: `cancel_plan(id)` (lo aprueba el usuario). Un plazo vencido termina en `failed` + `failure: timeout` y libera el target.
- [ ] El bloqueo es **por target**; un plan de host bloquea todo. `runner_status` dice quién bloquea.
- [ ] Nunca aplicar un plan antiguo o reemplazado "para probar": `runner_status`.
- [ ] Revisión pequeña: `propose_plan(patch=<diff unificado>, revises=<id>)`.
- [ ] El ensayo no ejecuta `command` ni `shell`, así que sus fallos solo se ven al aplicar: lo de solo lectura que haga falta, `vars: {ib_probe: true}`; lo que dependa de tareas anteriores, `when: not ansible_check_mode`.
- [ ] Un paso `command` debe ser idempotente de verdad: `creates:` sobre un fichero que exista después de ejecutarlo, o una comprobación previa.
- [ ] Para ver una salida: `vars: {ib_show_output: true}` o `debug`.
- [ ] nftables/iptables en el target al que se conecta: el informe avisa. Permite `ct state established` y el SSH del runner (`{{ ib_management_address }}`) **antes** de cargar reglas.
- [ ] Plan de host: `phase: 'n/m'`. Snapshots: VMs sí; LXC en `local-lvm` y host no.
- [ ] Nota del plan: `doc_mode: append_section` para una línea de Historial; `doc_on_failure: true` si debe quedar constancia aunque falle.
- [ ] Versiones: confirma el formato real (`apt-cache policy` como sonda, `image_tags`) antes de fijarlas.

## Lecturas en vez de planes
- [ ] Logs de tareas de Proxmox: `get_task_log(upid)`. IP de un guest: `get_guest`. Dueños: `file_owner`, `list_dir`, `user_id`. Proxys: `http_check(scheme="https", sni=…)`, `tls_check`.
- [ ] `egress_check` solo prueba una lista fija de hosts. Para otros (`caddyserver.com`, `api.cloudflare.com`), dilo y márcalo *no verificado*.
- [ ] `read_file` no lee secretos ni fuera de `/etc`, `/opt`, `/srv`, `/var/log`, `/home`, `/usr/local/etc`.
- [ ] Logs largos: `docker_logs(container, since=…, grep="…")` en vez de subir `lines`. `grep` es una cadena fija y busca en toda la ventana `since`/`until`.
- [ ] Reiniciar un contenedor del stack: preview_restart_container → restart_container, no un plan (el plan hace snapshot de la VM).

## Criterio
- [ ] Antes de recomendar un ajuste, di a quién más afecta.
- [ ] No des por hecho lo que el usuario no confirmó: pregúntalo o márcalo *no verificado*.
- [ ] Los reinicios del host los hace el usuario. Antes, revisa `onboot` de todos los guests.
