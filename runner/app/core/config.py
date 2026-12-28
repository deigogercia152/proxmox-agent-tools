import os
from dataclasses import dataclass, field
from pathlib import Path


def _list(name: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in os.environ.get(name, "").split(",") if v.strip())


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else None


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _verify_ssl(raw: str) -> bool | str:
    """'true'/'false' or a path to a CA bundle for the Proxmox certificate."""
    lowered = raw.strip().lower()
    if lowered in ("", "true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return raw


@dataclass(frozen=True)
class Policy:
    """What the runner is allowed to create or touch. Everything else is refused."""

    node: str = ""
    pool: str = "ai-managed"
    vmid_min: int = 1000
    vmid_max: int = 1999
    protected_vmids: tuple[int, ...] = ()
    lxc_templates: tuple[str, ...] = ()
    isos: tuple[str, ...] = ()
    # Cloud-init templates (VMIDs) that guests may be cloned from.
    vm_templates: tuple[int, ...] = ()
    storages: tuple[str, ...] = ()
    bridges: tuple[str, ...] = ()
    max_cores: int = 4
    max_memory_mb: int = 8192
    max_disk_gb: int = 64
    # Runner snapshots (ib-*) kept per guest; older ones are deleted after each new one. 0 keeps all.
    snapshot_keep: int = 3
    # create_lxc extras. Empty means refused: widening them is the user's decision.
    lxc_features: tuple[str, ...] = ()
    lxc_devices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    # Write scope: plans, approvals, doc writes, Proxmox actions. Only the Open WebUI native tool has it.
    api_key: str
    vault_dir: Path
    vault_folders: tuple[str, ...] = ("documentacion", "buenas-practicas")
    # Writes here need their own confirmation with a diff; a chat grant is not enough.
    guidelines_folder: str = "buenas-practicas"
    pve_host: str = ""
    pve_user: str = ""
    pve_token_name: str = ""
    pve_token_value: str = ""
    pve_verify_ssl: bool | str = True
    policy: Policy = field(default_factory=Policy)
    # Read scope: the diagnostics catalog. Only tools-server has it.
    read_key: str = ""
    # Local git repo with the Ansible inventory, roles and the applied plans.
    iac_dir: Path = Path("/data/iac")
    ssh_dir: Path = Path("/run/secrets")
    # Addresses of the management VM: never a target, whatever the inventory says.
    management_addresses: tuple[str, ...] = ()
    # Plan bundles and their state.
    data_dir: Path = Path("/data/runner")
    # LXC writes through community.proxmox.proxmox_pct_remote (see runner/requirements.yml).
    allow_pct_remote: bool = False
    # Roles shipped with this repo (ansible/roles), copied into every bundle next to iac/roles.
    managed_roles_dir: Path = Path("/app/managed-roles")
    # SSH users when the inventory does not set ib_read_user / ib_write_user for a target.
    read_user: str = "diag"
    write_user: str = "ansible"
    # ansible-playbook limits: the whole rehearsal, the whole apply and each task (0 = no task limit).
    plan_check_timeout_seconds: float = 900
    plan_apply_timeout_seconds: float = 3600
    plan_task_timeout_seconds: int = 600
    # A rehearsed plan older than this is refused at apply (0 = no limit).
    plan_max_age_hours: float = 24
    # Git history of the vault (one commit per write) and the file touched after each write so the
    # host's vault-sync.path unit runs a sync at once; its status file is read by vault_sync_status.
    vault_git: bool = True
    vault_sync_trigger: Path | None = None
    vault_sync_status: Path | None = None
    # Yolo: the state the user's ib-yolo writes (mounted read-only) and the append-only log. Unset = no Yolo.
    yolo_state_file: Path | None = None
    yolo_log_file: Path = Path("/data/yolo/yolo.log")
    # Compose projects whose containers restart_container may restart (preview + approval, no snapshot).
    restart_projects: tuple[str, ...] = ("arr-stack", "onepacerr")

    @property
    def inventory_file(self) -> Path:
        return self.iac_dir / "inventory.yml"


def load_settings() -> Settings:
    api_key = os.environ.get("RUNNER_API_KEY", "")
    read_key = os.environ.get("RUNNER_READ_KEY", "")
    if len(api_key) < 32 or len(read_key) < 32:
        raise RuntimeError("RUNNER_API_KEY and RUNNER_READ_KEY must be set (at least 32 characters each).")
    if api_key == read_key:
        raise RuntimeError("RUNNER_API_KEY and RUNNER_READ_KEY must be different.")
    policy = Policy(
        node=os.environ.get("PVE_NODE", ""),
        pool=os.environ.get("AI_POOL", "ai-managed"),
        vmid_min=_int("AI_VMID_MIN", 1000),
        vmid_max=_int("AI_VMID_MAX", 1999),
        protected_vmids=tuple(int(v) for v in _list("PROTECTED_VMIDS")),
        lxc_templates=_list("ALLOWED_LXC_TEMPLATES"),
        isos=_list("ALLOWED_ISOS"),
        vm_templates=tuple(int(v) for v in _list("ALLOWED_VM_TEMPLATES")),
        storages=_list("ALLOWED_STORAGES"),
        bridges=_list("ALLOWED_BRIDGES"),
        max_cores=_int("MAX_CORES", 4),
        max_memory_mb=_int("MAX_MEMORY_MB", 8192),
        max_disk_gb=_int("MAX_DISK_GB", 64),
        snapshot_keep=_int("SNAPSHOT_KEEP", 3),
        lxc_features=_list("LXC_ALLOWED_FEATURES"),
        lxc_devices=_list("LXC_ALLOWED_DEVICES"),
    )
    return Settings(
        api_key=api_key,
        vault_dir=Path(os.environ.get("VAULT_DIR", "/data/vault")),
        vault_folders=_list("VAULT_FOLDERS") or ("documentacion", "buenas-practicas"),
        guidelines_folder=os.environ.get("GUIDELINES_FOLDER", "buenas-practicas"),
        pve_host=os.environ.get("PVE_HOST", ""),
        pve_user=os.environ.get("PVE_USER", ""),
        pve_token_name=os.environ.get("PVE_TOKEN_NAME", ""),
        pve_token_value=os.environ.get("PVE_TOKEN_VALUE", ""),
        pve_verify_ssl=_verify_ssl(os.environ.get("PVE_VERIFY_SSL", "true")),
        policy=policy,
        read_key=read_key,
        iac_dir=Path(os.environ.get("IAC_DIR", "/data/iac")),
        ssh_dir=Path(os.environ.get("SSH_DIR", "/run/secrets")),
        management_addresses=_list("MANAGEMENT_ADDRESSES"),
        data_dir=Path(os.environ.get("RUNNER_DATA_DIR", "/data/runner")),
        allow_pct_remote=os.environ.get("ALLOW_PCT_REMOTE", "false").strip().lower() in ("1", "true", "yes"),
        managed_roles_dir=Path(os.environ.get("MANAGED_ROLES_DIR", "/app/managed-roles")),
        read_user=os.environ.get("RUNNER_READ_USER", "diag"),
        write_user=os.environ.get("RUNNER_WRITE_USER", "ansible"),
        plan_check_timeout_seconds=_float("PLAN_CHECK_TIMEOUT_SECONDS", 900),
        plan_apply_timeout_seconds=_float("PLAN_APPLY_TIMEOUT_SECONDS", 3600),
        plan_task_timeout_seconds=_int("PLAN_TASK_TIMEOUT_SECONDS", 600),
        plan_max_age_hours=_float("PLAN_MAX_AGE_HOURS", 24),
        vault_git=os.environ.get("VAULT_GIT", "true").strip().lower() in ("1", "true", "yes"),
        vault_sync_trigger=_path("VAULT_SYNC_TRIGGER"),
        vault_sync_status=_path("VAULT_SYNC_STATUS"),
        yolo_state_file=_path("YOLO_STATE_FILE"),
        yolo_log_file=_path("YOLO_LOG_FILE") or Path("/data/yolo/yolo.log"),
        restart_projects=_list("RESTART_CONTAINER_PROJECTS") or ("arr-stack", "onepacerr"),
    )
