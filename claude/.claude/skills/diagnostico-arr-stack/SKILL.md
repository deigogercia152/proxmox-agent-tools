---
name: diagnostico-arr-stack
description: Diagnosticar fallos del stack de medios (Sonarr, Radarr, Prowlarr, Bazarr, qBittorrent, Jellyfin, Seerr). Usar cuando un servicio no encuentra contenido, subtítulos o indexadores.
---

# Diagnóstico del arr-stack

Orden fijo: logs, luego red, luego configuración. No cambies nada hasta tener la causa.

1. [ ] **Logs del contenedor**: `docker_ps` en el target y `docker_logs(container, lines=300)`. Para un episodio o una hora concretos, `docker_logs(container, since=…, grep="S17")`. Qué torrents tiene qBittorrent y en qué estado: `qbit_torrents(target, name_contains="…")`. Busca errores de DNS, TLS, 401/403 y timeouts.
2. [ ] **DNS y salida dentro del contenedor**: los errores de resolución suelen ser la causa (caso Bazarr 2026-10-25). `dns_lookup` y `egress_check` en el target; `docker_inspect` para red y DNS del contenedor.
3. [ ] **Configuración**: `read_file` de la config (`/srv/appdata/<app>/…`). Los valores sensibles salen como `[REDACTED]`: no los pidas.
4. [ ] **Rutas**: `list_dir`/`file_owner` para dueños y permisos de `/srv/storage` (uid del contenedor, PUID/PGID).
5. [ ] Propón el cambio solo con la causa demostrada, diciendo a qué más afecta (otros servicios del stack, hardlinks).
