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
from .containers import router as containers_router
from .containers.service import ContainerService
from .core.config import Settings, load_settings
from .core.keys import KeyUnavailable, public_key
from .core.security import bearer_key_guard
from .docs import router as docs_router
from .docs.grants import GrantStore
from .docs.history import VaultHistory
from .docs.writer import NoteWriter
from .enroll import router as enroll_router
from .enroll.service import EnrollService, creation_fingerprints, git_commit, guest_addresses, guest_file_reader
from .inventory.targets import Inventory
from .plans import router as plans_router
from .plans.ansible_cli import AnsibleCli
from .plans.safety import ProxmoxSnapshots, SafetyHooks
from .plans.secrets import SecretStore
from .plans.service import PlanService, git_recorder
from .proxmox import router as proxmox_router
from .proxmox.actions import ActionService, ProxmoxApiWriter
from . import status as status_router
from .yolo import router as yolo_router
from .yolo.service import SshExecutor, YoloService


def load_inventory(settings: Settings) -> Inventory:
    return Inventory.load(
        settings.inventory_file,
        protected_vmids=settings.policy.protected_vmids,
        protected_addresses=settings.management_addresses,
    )


def enrolled_known_hosts(settings: Settings) -> tuple:
    """Host keys written by enroll_guest, trusted next to the bootstrap's secrets/known_hosts."""
    return (settings.iac_dir / "known_hosts",)


def write_public_key(settings: Settings) -> str:
    """The runner write key, or "" when it is missing (cloning then refuses; LXCs are created without it)."""
    try:
        return public_key(settings.ssh_dir / "ansible_ssh_key")
    except (FileNotFoundError, KeyUnavailable):
        return ""


def read_transport(settings: Settings) -> SshTransport:
    return SshTransport(
        settings.ssh_dir / "diag_ssh_key",
        settings.ssh_dir / "known_hosts",
        user=settings.read_user,
        extra_known_hosts=enrolled_known_hosts(settings),
    )


def build_enroll(settings: Settings, actions: ActionService, api) -> EnrollService:
    def main_inventory() -> dict:
        import yaml  # shipped with ansible-core

        return yaml.safe_load(settings.inventory_file.read_text(encoding="utf-8"))

    return EnrollService(
        inventory=lambda: load_inventory(settings),
        main_inventory=main_inventory,
        iac_dir=settings.iac_dir,
        guests=actions.guests,
        read_guest_file=guest_file_reader(api),
        transport=read_transport(settings),
        protected_vmids=settings.policy.protected_vmids,
        protected_addresses=settings.management_addresses,
        commit=git_commit(settings.iac_dir),
        addresses=guest_addresses(api),
        creation_fingerprints=creation_fingerprints(api),
    )


def build_plans(settings: Settings, writer: NoteWriter, catalog: CatalogService | None) -> PlanService:
    snapshots = None
    if settings.pve_host:
        snapshots = ProxmoxSnapshots(ProxmoxApiWriter(settings).api, settings.policy.protected_vmids)
    hooks = SafetyHooks(
        inventory=lambda: load_inventory(settings),
        snapshots=snapshots,
        transport=read_transport(settings),
        catalog_run=catalog.run if catalog else None,
        data_dir=settings.data_dir,
        snapshot_keep=settings.policy.snapshot_keep,
    )
    return PlanService(
        data_dir=settings.data_dir,
        inventory=lambda: load_inventory(settings),
        runner=AnsibleCli(
            settings.ssh_dir / "vault_password",
            check_timeout=settings.plan_check_timeout_seconds,
            apply_timeout=settings.plan_apply_timeout_seconds,
            task_timeout=settings.plan_task_timeout_seconds,
        ),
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
        known_hosts=enrolled_known_hosts(settings),
        recorder=git_recorder(settings.iac_dir),
        hooks=hooks,
        max_age_hours=settings.plan_max_age_hours,
    )


def build_yolo(settings: Settings, writer: NoteWriter, actions: ActionService | None) -> YoloService | None:
    if settings.yolo_state_file is None:
        return None
    snapshot = None
    if actions is not None and settings.pve_host:
        api = ProxmoxApiWriter(settings).api

        def snapshot(target, name):
            guest = next((g for g in actions.guests() if int(g.get("vmid", -1)) == target.vmid), None)
            if guest is None:
                return {"snapshot": None, "reason": "not a guest of the AI pool"}
            endpoint = getattr(api.nodes(guest["node"]), guest["type"])(target.vmid)
            upid = endpoint.snapshot.post(snapname=name, description="Yolo mode: before the first command")
            return {"snapshot": name, "upid": upid}

    return YoloService(
        state_file=settings.yolo_state_file,
        log_file=settings.yolo_log_file,
        inventory=lambda: load_inventory(settings),
        executor=SshExecutor(
            settings.ssh_dir / "ansible_ssh_key",
            (settings.ssh_dir / "known_hosts", *enrolled_known_hosts(settings)),
            write_user=settings.write_user,
        ),
        notes=writer,
        snapshot=snapshot,
        docs_folder=settings.vault_folders[0],
    )


def build_containers(settings: Settings, plans: PlanService | None) -> ContainerService:
    def busy(name: str) -> bool:
        active = plans.active() if plans is not None else []
        return any(p.get("tier") == "host" or name in (p.get("targets") or []) for p in active)

    return ContainerService(
        inventory=lambda: load_inventory(settings),
        executor=SshExecutor(
            settings.ssh_dir / "ansible_ssh_key",
            (settings.ssh_dir / "known_hosts", *enrolled_known_hosts(settings)),
            write_user=settings.write_user,
            timeout=120,
        ),
        projects=settings.restart_projects,
        log_file=settings.data_dir / "containers" / "restarts.log",
        busy=busy,
    )


def create_app(
    settings: Settings | None = None,
    grants: GrantStore | None = None,
    actions: ActionService | None = None,
    catalog: CatalogService | None = None,
    plans: PlanService | None = None,
    enroll: EnrollService | None = None,
    yolo: YoloService | None = None,
    containers: ContainerService | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    if actions is None and settings.pve_host:
        proxmox = ProxmoxApiWriter(settings)
        # The runner write key goes into cloned VMs (cloud-init) and new LXCs, so they can be enrolled.
        actions = ActionService(
            settings.policy, proxmox, ssh_public_key=lambda: write_public_key(settings)
        )
        if enroll is None and settings.read_key:
            enroll = build_enroll(settings, actions, proxmox.api)
    if catalog is None and settings.read_key:
        catalog = CatalogService(lambda: load_inventory(settings), read_transport(settings))

    app = FastAPI(
        title="Infra-Brain Runner",
        version="2.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    write = [Depends(bearer_key_guard(settings.api_key))]
    history = VaultHistory(settings.vault_dir) if settings.vault_git else None
    writer = NoteWriter(
        settings.vault_dir, settings.vault_folders, history=history, sync_trigger=settings.vault_sync_trigger
    )
    if plans is None and settings.read_key:  # production settings; tests inject their own
        plans = build_plans(settings, writer, catalog)
    app.include_router(
        docs_router.build_router(writer, grants or GrantStore(), settings.guidelines_folder), dependencies=write
    )
    app.include_router(proxmox_router.build_router(actions), dependencies=write)
    app.include_router(plans_router.build_router(plans), dependencies=write)
    app.include_router(enroll_router.build_router(enroll), dependencies=write)
    if yolo is None:
        yolo = build_yolo(settings, writer, actions)
    app.include_router(yolo_router.build_router(yolo), dependencies=write)
    if containers is None and settings.read_key:  # production settings; tests inject their own
        containers = build_containers(settings, plans)
    app.include_router(containers_router.build_router(containers), dependencies=write)
    app.include_router(
        status_router.build_router(
            version=app.version,
            plans=plans,
            history=history,
            yolo=yolo,
            vault=lambda: status_router.sync_status(
                settings.vault_dir, settings.vault_folders, settings.vault_sync_status, settings.vault_sync_trigger
            ),
            trigger=settings.vault_sync_trigger,
        ),
        dependencies=write,
    )
    if settings.read_key:
        read = [Depends(bearer_key_guard(settings.read_key))]
        app.include_router(catalog_router.build_router(catalog), dependencies=read)
    return app
