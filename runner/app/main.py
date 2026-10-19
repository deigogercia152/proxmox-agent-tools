"""Infra-Brain runner: the only component with credentials. Never registered in Open WebUI.

Two scopes, two keys:
- read  (RUNNER_READ_KEY): the diagnostics catalog. Only tools-server calls it.
- write (RUNNER_API_KEY):  doc writes, Proxmox actions and plans. Only the Open WebUI
  native tool (openwebui/infra_brain_actions.py) calls it, after the human confirmed.
"""

from fastapi import Depends, FastAPI

from .catalog import router as catalog_router
from .catalog.service import CatalogService
from .catalog.transport import SshTransport
from .core.config import Settings, load_settings
from .core.security import bearer_key_guard
from .docs import router as docs_router
from .docs.grants import GrantStore
from .docs.writer import NoteWriter
from .inventory.targets import Inventory
from .plans import router as plans_router
from .plans.ansible_cli import AnsibleCli
from .plans.safety import ProxmoxSnapshots, SafetyHooks
from .plans.secrets import SecretStore
from .plans.service import PlanService, git_recorder
from .proxmox import router as proxmox_router
from .proxmox.actions import ActionService, ProxmoxApiWriter


def load_inventory(settings: Settings) -> Inventory:
    return Inventory.load(
        settings.inventory_file,
        protected_vmids=settings.policy.protected_vmids,
        protected_addresses=settings.management_addresses,
    )


def build_plans(settings: Settings, writer: NoteWriter, catalog: CatalogService | None) -> PlanService:
    snapshots = None
    if settings.pve_host:
        snapshots = ProxmoxSnapshots(ProxmoxApiWriter(settings).api, settings.policy.protected_vmids)
    hooks = SafetyHooks(
        inventory=lambda: load_inventory(settings),
        snapshots=snapshots,
        transport=SshTransport(settings.ssh_dir / "diag_ssh_key", settings.ssh_dir / "known_hosts", user=settings.read_user),
        catalog_run=catalog.run if catalog else None,
        data_dir=settings.data_dir,
    )
    return PlanService(
        data_dir=settings.data_dir,
        inventory=lambda: load_inventory(settings),
        runner=AnsibleCli(settings.ssh_dir / "vault_password"),
        secrets=SecretStore(settings.iac_dir / "secrets", settings.ssh_dir / "vault_password"),
        notes=writer,
        docs_folder=settings.vault_folders[0],
        roles_dir=settings.iac_dir / "roles",
        managed_roles_dir=settings.managed_roles_dir,
        ssh_dir=settings.ssh_dir,
        protected_vmids=settings.policy.protected_vmids,
        protected_addresses=settings.management_addresses,
        allow_pct_remote=settings.allow_pct_remote,
        write_user=settings.write_user,
        recorder=git_recorder(settings.iac_dir),
        hooks=hooks,
    )


def create_app(
    settings: Settings | None = None,
    grants: GrantStore | None = None,
    actions: ActionService | None = None,
    catalog: CatalogService | None = None,
    plans: PlanService | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    if actions is None and settings.pve_host:
        actions = ActionService(settings.policy, ProxmoxApiWriter(settings))
    if catalog is None and settings.read_key:
        transport = SshTransport(settings.ssh_dir / "diag_ssh_key", settings.ssh_dir / "known_hosts", user=settings.read_user)
        catalog = CatalogService(lambda: load_inventory(settings), transport)

    app = FastAPI(
        title="Infra-Brain Runner",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    write = [Depends(bearer_key_guard(settings.api_key))]
    writer = NoteWriter(settings.vault_dir, settings.vault_folders)
    if plans is None and settings.read_key:  # production settings; tests inject their own
        plans = build_plans(settings, writer, catalog)
    app.include_router(
        docs_router.build_router(writer, grants or GrantStore(), settings.guidelines_folder), dependencies=write
    )
    app.include_router(proxmox_router.build_router(actions), dependencies=write)
    app.include_router(plans_router.build_router(plans), dependencies=write)
    if settings.read_key:
        read = [Depends(bearer_key_guard(settings.read_key))]
        app.include_router(catalog_router.build_router(catalog), dependencies=read)
    return app
