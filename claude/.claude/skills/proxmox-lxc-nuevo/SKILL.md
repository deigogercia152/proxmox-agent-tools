---
name: proxmox-lxc-nuevo
description: Crear un contenedor LXC nuevo en Proxmox y dejarlo gestionado por el runner (red, dispositivos, alta, acceso, DNS). Usar cuando el usuario pida un LXC o mover un servicio a uno.
---

# LXC nuevo

## 1. Crear (una llamada)
- [ ] `get_proxmox_policy`: plantillas, storages, puentes y `lxc_features`/`lxc_devices` permitidos.
- [ ] `preview_create_lxc` con todo de una vez: `extra_nets` (p. ej. vmbr2), `features: ["nesting"]`, `devices` (`/dev/net/tun`, `/dev/dri/renderD128` con su `gid`), `timezone: "Europe/Madrid"` (si no, UTC), `onboot`.
- [ ] Si la política no permite un extra, **no lo rodees**: díselo al usuario (es su decisión ampliar `ALLOWED_BRIDGES`, `LXC_ALLOWED_FEATURES` o `LXC_ALLOWED_DEVICES`).
- [ ] Los *bind mounts* no se pueden por API (solo root@pam): plan de host por fases (`pct set <vmid> -mp0 …`) con `start: false` en la creación.
- [ ] Sin contraseña de root: se entra con `pct enter <vmid>` en el host o por SSH con la clave del runner.

## 2. Dar de alta
- [ ] `preview_enroll_guest(name, vmid, address="auto")`: descubre la IP y compara la huella con el log de creación. Si dice que no coincide, **para**.
- [ ] Sin log: enseña la huella al usuario para que la compare en la consola.

## 3. Primer plan
- [ ] Roles `ib_access` (`ib_identity: agent`) y `baseline`; con DHCP y DNS propio, `ib_dns` (`ib_dns_servers`). `pct set --nameserver` no basta: dhclient lo pisa.
- [ ] Debian 13: ssh va por `ssh.socket` (los roles ya lo tienen en cuenta) y la zona horaria por defecto es UTC.
- [ ] Comprobaciones de solo lectura que el plan necesite (p. ej. `stat -c %g /dev/dri/renderD128`): `vars: {ib_probe: true}`.

## 4. Documentar
- [ ] Ficha de la máquina + nota de cambio en un lote (skill `homelab-docs`).
