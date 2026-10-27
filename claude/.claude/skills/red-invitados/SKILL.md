---
name: red-invitados
description: Añadir un invitado o un servicio nuevo a la red de invitados (LXC guest-nw con Tailscale, Caddy y nftables en vmbr2). Usar cuando el usuario quiera compartir un servicio con alguien de fuera.
---

# Red de invitados (guest-nw)

Fuente de verdad: la ficha de `guest-nw` y su nota de cambio en el vault (`list_notes("documentacion", details=true)`). Si algo de aquí no coincide con ellas, mandan ellas.

## Servicio nuevo
- [ ] Puerto libre en Caddy: `listening_ports` en guest-nw. Un sitio por puerto o por nombre; no reutilices uno.
- [ ] Backend alcanzable desde guest-nw: `http_check` desde el target del backend y reglas de nftables de guest-nw hacia él (solo ese puerto y esa IP).
- [ ] Plan sobre guest-nw: bloque de Caddy + regla nftables. Las reglas permiten `ct state established,related` y el SSH desde `{{ ib_management_address }}` antes de todo (el informe avisa del riesgo).
- [ ] Health check del plan: `http_check(scheme="https", sni="<nombre>.ts.net", port=…)` y `tls_check(sni=…)` para emisor y caducidad.

## Invitado nuevo
- [ ] Tailscale: compartir el nodo o el servicio lo hace el usuario en la consola de Tailscale; la IA no toca ACLs ni claves (`tskey-…` es un secreto).
- [ ] Si hace falta una NIC más en vmbr2: `create_lxc` con `extra_nets` (o `set_guest_options`) según la política.

## Al terminar
- [ ] Nota de cambio + Historial de guest-nw en un lote (skill `homelab-docs`).
