"""Read-only OpenAPI tool server for Open WebUI.

Register it in Open WebUI under Admin Settings -> External Tools as
http://tools-server:8000 with the TOOLS_API_KEY bearer key. The same tools are served
over MCP at http://tools-server:8000/mcp, behind the same key. Nothing here writes:
Proxmox actions, plans and doc edits live in the runner, behind a human confirmation.
Diagnostics are forwarded to the runner's read catalog with its read-only key.
"""

from fastapi import Depends, FastAPI

from .core.config import Settings, load_settings
from .core.security import bearer_key_guard
from .diagnostics import router as diagnostics_router
from .diagnostics.client import Diagnostics, RunnerDiagnostics
from .mcp_server import mount_mcp
from .proxmox import router as proxmox_router
from .proxmox.reader import ProxmoxApiReader, ProxmoxReader
from .registry import router as registry_router
from .registry.reader import RegistryReader
from .vault import router as vault_router


def create_app(
    settings: Settings | None = None,
    reader: ProxmoxReader | None = None,
    diagnostics: Diagnostics | None = None,
    registry: RegistryReader | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    if reader is None and settings.pve_host:
        reader = ProxmoxApiReader(settings)
    if diagnostics is None and settings.runner_url:
        diagnostics = RunnerDiagnostics(settings.runner_url, settings.runner_read_key)

    app = FastAPI(
        title="Infra-Brain Read Tools",
        description="Read-only tools: guidelines, Home Lab docs, Proxmox state, machine diagnostics and image tags.",
        version="2.0.0",
        dependencies=[Depends(bearer_key_guard(settings.api_key))],
    )
    app.include_router(vault_router.build_router(settings))
    app.include_router(proxmox_router.build_router(reader))
    app.include_router(diagnostics_router.build_router(diagnostics))
    app.include_router(registry_router.build_router(registry or RegistryReader()))
    # Claude Code reaches the same read tools over MCP (streamable HTTP) at /mcp.
    mount_mcp(app, settings.api_key)
    return app
