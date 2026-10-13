"""Read-only OpenAPI tool server for Open WebUI.

Register it in Open WebUI under Admin Settings -> External Tools as
http://tools-server:8000 with the TOOLS_API_KEY bearer key. Nothing here writes:
Proxmox actions and doc edits live in the executor, behind a human confirmation.
"""

from fastapi import Depends, FastAPI

from .core.config import Settings, load_settings
from .core.security import bearer_key_guard
from .proxmox import router as proxmox_router
from .proxmox.reader import ProxmoxApiReader, ProxmoxReader
from .vault import router as vault_router


def create_app(settings: Settings | None = None, reader: ProxmoxReader | None = None) -> FastAPI:
    settings = settings or load_settings()
    if reader is None and settings.pve_host:
        reader = ProxmoxApiReader(settings)

    app = FastAPI(
        title="Infra-Brain Read Tools",
        description="Read-only tools: guidelines, Home Lab docs and Proxmox state.",
        version="2.0.0",
        dependencies=[Depends(bearer_key_guard(settings.api_key))],
    )
    app.include_router(vault_router.build_router(settings))
    app.include_router(proxmox_router.build_router(reader))
    return app
