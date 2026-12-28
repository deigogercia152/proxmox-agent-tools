---
name: red-invitados
description: Añadir un invitado o un servicio nuevo a la red de invitados (LXC guest-nw con Tailscale, Caddy, dnsmasq y nftables en vmbr2). Usar cuando el usuario quiera compartir un servicio con alguien de fuera.
---

# Red de invitados (guest-nw)

Fuente de verdad: la ficha de `guest-nw` y su nota de cambio en el vault (`list_notes("documentacion/maquinas", details=true)` y `list_notes("documentacion/cambios")`). Si algo de aquí no coincide con ellas, mandan ellas.

## Cómo entra un invitado
- [ ] Forma normal: `https://<app>.guest.karlingas.com`. dnsmasq en guest-nw resuelve solo `guest.karlingas.com`, solo por `tailscale0` y sin reenvío; el puerto 53 solo está abierto por `tailscale0`. El certificado es un comodín por DNS-01 en Cloudflare.
- [ ] El sitio `karlingas-share.<tailnet>.ts.net` sigue como alternativa y hay gente usándolo.
- [ ] Decisión y motivos: `documentacion/decisiones/2026-11-06-dominio-guest-dns-dividido.md`.

## Servicio nuevo
- [ ] Un servicio nuevo no toca DNS ni certificados: `@host` y `handle` en el sitio comodín del Caddyfile.
- [ ] Backend alcanzable desde guest-nw: `http_check` desde el target del backend y reglas de nftables de guest-nw hacia él (solo ese puerto y esa IP).
- [ ] Plan sobre guest-nw: `@host` y `handle` de Caddy + regla nftables. Las reglas permiten `ct state established,related` y el SSH desde `{{ ib_management_address }}` antes de todo (el informe avisa del riesgo).
- [ ] Health check del plan: `http_check(scheme="https", sni="<app>.guest.karlingas.com", port=…)` y `tls_check(sni=…)` para emisor y caducidad. Si dan `Unknown operation`, el `ib-diag` de guest-nw es antiguo (ver `pendientes.md`): comprueba con `curl` en el plan.

## Caddy y certificados
- [ ] `EnvironmentFile` (`/etc/caddy/cloudflare.env`) se lee **al arrancar**. Si cambia después, `reload` no sirve y falla con `API token '' appears invalid`: usa `restart`. Un `caddy validate` que cargue el fichero a mano **no** prueba que el proceso en marcha lo tenga.
- [ ] Sitio `*.ts.net` en el mismo Caddyfile que otro con bloque `tls` propio: tras un reinicio el 2026-11-06 perdió el certificado de Tailscale y Caddy intentó ACME público (`NXDOMAIN`). Se arregló con `tls { get_certificate tailscale }` en ese sitio. Causa *no demostrada*: la documentación de Caddy dice que suele ser innecesario, así que mantenlo y comprueba el nombre después de cada reinicio.
- [ ] Antes de reiniciar el proxy, di al usuario qué nombres dejan de responder si algo sale mal, y comprueba el nombre **antiguo** antes que el nuevo.
- [ ] Binario con módulos (`caddy.cloudflare`): `dpkg-divert` primero, para que `apt` siga actualizando `caddy.default`, y luego `update-alternatives --install`, sin `--slave` inventados.
- [ ] Token de Cloudflare: lo escribe el usuario a mano (`pct enter <vmid>`). El plan solo crea el fichero vacío (`force: false`, `mode: '0600'`) y nunca lo muestra (`no_log: true`).

## Invitado nuevo
- [ ] Tailscale: compartir el nodo o el servicio lo hace el usuario en la consola de Tailscale; la IA no toca ACLs ni claves (`tskey-…` es un secreto).
- [ ] Si hace falta una NIC más en vmbr2: `create_lxc` con `extra_nets` (o `set_guest_options`) según la política.

## Al terminar
- [ ] Nota de cambio + Historial de guest-nw en un lote (skill `homelab-docs`).
