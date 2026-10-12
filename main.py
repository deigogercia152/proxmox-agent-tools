from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import os

app = FastAPI(
    title="Proxmox Infra-Brain Tools",
    description="Herramientas para que el agente de IA gestione la infraestructura.",
    version="1.0.0"
)

# Configuración CORS (Obligatorio para que Open WebUI lea el OpenAPI.json)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], # En producción se puede limitar a la IP de Open WebUI
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

OBSIDIAN_PATH = "/app/obsidian_docs"

# Esquemas de datos claros para que el LLM los entienda a través de OpenAPI
class DeploymentRequest(BaseModel):
    service_name: str = Field(..., description="Nombre del servicio a desplegar (ej. 'nginx-proxy').")
    type: str = Field(..., description="Tipo de despliegue: 'lxc' o 'vm'.")
    requirements: dict = Field(default={}, description="Diccionario con recursos, ej. {'ram': 2048, 'cores': 2}.")

@app.get("/tools/read_guidelines", operation_id="read_guidelines", summary="Leer normas de Obsidian")
def read_guidelines(topic: str):
    """
    Busca y lee las buenas prácticas sobre un tema específico en la bóveda de Obsidian.
    DEBES usar esta herramienta ANTES de proponer cualquier configuración de infraestructura.
    """
    if not os.path.exists(OBSIDIAN_PATH):
        raise HTTPException(status_code=404, detail="Directorio de Obsidian no encontrado en el servidor.")
    
    try:
        files = os.listdir(OBSIDIAN_PATH)
        return {"topic_searched": topic, "available_files": files, "content": "Contenido simulado por ahora."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/tools/propose_deployment", operation_id="propose_deployment", summary="Simular despliegue en Proxmox")
def propose_deployment(request: DeploymentRequest):
    """
    Simula y valida un plan de despliegue en Proxmox. No crea la máquina real, 
    solo devuelve el plan validado para que el usuario lo apruebe.
    """
    return {
        "status": "pending_approval",
        "message": f"Plan generado para {request.service_name} ({request.type}). Requiere confirmación manual.",
        "requested_resources": request.requirements
    }