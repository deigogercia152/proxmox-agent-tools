from fastapi import FastAPI, HTTPException
import os

app = FastAPI(
    title="Proxmox Infra-Brain",
    description="API de herramientas para gestión de Proxmox y lectura de Obsidian"
)

OBSIDIAN_PATH = "/app/obsidian_docs"

@app.get("/tools/read_guidelines")
def read_guidelines(topic: str):
    """
    Busca y lee las buenas prácticas sobre un tema específico en la bóveda de Obsidian.
    """
    if not os.path.exists(OBSIDIAN_PATH):
        raise HTTPException(status_code=404, detail="Bóveda no encontrada")
    
    files = os.listdir(OBSIDIAN_PATH)
    return {"message": f"Buscando '{topic}'. Archivos disponibles: {files}"}

@app.post("/tools/propose_deployment")
def propose_deployment(service_name: str, type: str, requirements: dict):
    """
    Simula la creación de un plan de despliegue antes de tocar Proxmox.
    """
    return {
        "status": "pending_approval",
        "plan": f"Proponiendo desplegar {service_name} como {type} con {requirements}"
    }