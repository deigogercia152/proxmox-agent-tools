---
name: homelab-docs
description: Escribir o reorganizar la documentación del vault (fichas de máquina, notas de cambio, pendientes, traspaso de sesión). Usar en cada cambio aplicado y antes de compactar la conversación.
---

# Documentación del homelab

Las reglas mandan: `read_guidelines("documentacion")` (nota `buenas-practicas/documentacion.md`) al empezar. Esta skill es la lista de comprobación, no las sustituye.

## Antes de escribir
- [ ] `list_notes("documentacion/<carpeta>", details=true)` con la carpeta más estrecha que sirva (`maquinas`, `cambios`…): localiza las notas por título, `tipo`, `maquinas` y enlaces. Abre con `read_note` solo las que vas a tocar.
- [ ] Lo que no has comprobado tú va marcado *según el usuario* o *no verificado*.
- [ ] Nada de secretos: nómbralos (`secret_<nombre>`), nunca su valor.

## Por cada cambio aplicado
- [ ] Nota de cambio `documentacion/cambios/AAAA-MM-DD-<tema>.md` (frontmatter `tipo: cambio`, `fecha`, `maquinas: [vmid…]`, `estado`).
- [ ] Línea en el Historial de cada ficha afectada: en el mismo plan con `doc_mode: append_section`, o en el lote de notas.
- [ ] `pendientes.md`: lo que queda abierto, con enlace a la nota de cambio.
- [ ] Todo en **un lote**: `preview_doc_batch([...])` → `apply_doc_batch(token)`. Una sola aprobación (automática si todo es `documentacion/` sin secretos).

## Mover, renombrar, archivar
- [ ] `preview_move_notes` / `preview_archive_notes` → `move_notes(token)` / `archive_notes(token)`. Reescriben los `[[enlaces]]`; nunca borran.
- [ ] Los enlaces markdown `[texto](x.md)` no se reescriben: revísalos a mano.
- [ ] Después, `vault_sync_status`: si hay copias `(conflicted copy …)`, díselo al usuario.

## Traspaso de sesión (`documentacion/operacion/sesion-actual.md`)
- [ ] Al empezar: léela.
- [ ] Antes de una compactación o al parar: actualízala con qué se está haciendo, qué espera respuesta del usuario e ids de planes (`propose_plan`, `get_plan`).
- [ ] Guarda también 1–3 hechos en Engram con su `fuente:` (ver `docs/engram.md`).
