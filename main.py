from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

app = FastAPI(
    title="Proxmox Infra-Brain Tools",
    description="Herramientas para que el agente de IA gestione la infraestructura.",
    version="1.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # limitar más adelante a Open WebUI
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

GUIDELINES_DIR = Path("/data/guidelines")  # solo lectura
DOCS_DIR = Path("/data/docs")              # lectura/escritura
MAX_CHARS = 20_000


def _search_markdown(base: Path, topic: str) -> dict:
    """Devuelve el contenido de los .md de `base` que coincidan con `topic`."""
    if not base.is_dir():
        raise HTTPException(status_code=404, detail=f"Directorio no encontrado: {base}")

    root = base.resolve()
    topic_l = topic.strip().lower()
    results, used = [], 0

    for path in sorted(root.rglob("*.md")):
        rel = path.relative_to(root)
        # ignorar carpetas ocultas (.obsidian, .trash, .stversions...) y symlinks
        if any(part.startswith(".") for part in rel.parts) or path.is_symlink():
            continue
        if not path.resolve().is_relative_to(root):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if topic_l and topic_l not in text.lower() and topic_l not in str(rel).lower():
            continue
        if used + len(text) > MAX_CHARS:
            text = text[: max(0, MAX_CHARS - used)] + "\n[... truncado ...]"
        results.append({"file": str(rel), "content": text})
        used += len(text)
        if used >= MAX_CHARS:
            break

    return {
        "topic_searched": topic,
        "files_found": [r["file"] for r in results],
        "documents": results,
    }


class DeploymentRequest(BaseModel):
    service_name: str = Field(..., description="Nombre del servicio a desplegar (ej. 'nginx-proxy').")
    type: str = Field(..., description="Tipo de despliegue: 'lxc' o 'vm'.")
    requirements: dict = Field(default={}, description="Recursos, ej. {'ram': 2048, 'cores': 2}.")


@app.get("/tools/read_guidelines", operation_id="read_guidelines", summary="Leer buenas prácticas")
def read_guidelines(
    topic: str = Query("", description="Tema o palabra clave a buscar. Vacío para leer todo."),
):
    """
    Lee las buenas prácticas del usuario (solo lectura).
    DEBES usar esta herramienta ANTES de proponer cualquier configuración de infraestructura.
    """
    return _search_markdown(GUIDELINES_DIR, topic)


@app.get("/tools/read_docs", operation_id="read_docs", summary="Leer documentación del Home Lab")
def read_docs(
    topic: str = Query("", description="Tema o palabra clave a buscar. Vacío para leer todo."),
):
    """Lee la documentación del Home Lab (servicios, incidencias, despliegues)."""
    return _search_markdown(DOCS_DIR, topic)


@app.post("/tools/propose_deployment", operation_id="propose_deployment", summary="Simular despliegue en Proxmox")
def propose_deployment(request: DeploymentRequest):
    """Simula un plan de despliegue. No crea nada real; el usuario debe aprobarlo."""
    return {
        "status": "pending_approval",
        "message": f"Plan generado para {request.service_name} ({request.type}). Requiere confirmación manual.",
        "requested_resources": request.requirements,
    }