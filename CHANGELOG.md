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
