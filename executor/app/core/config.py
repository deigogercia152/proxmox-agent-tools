import os
from dataclasses import dataclass, field
from pathlib import Path


def _list(name: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in os.environ.get(name, "").split(",") if v.strip())


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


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
    """What the executor is allowed to create or touch. Everything else is refused."""

    node: str = ""
    pool: str = "ai-managed"
    vmid_min: int = 1000
    vmid_max: int = 1999
    protected_vmids: tuple[int, ...] = ()
    lxc_templates: tuple[str, ...] = ()
    isos: tuple[str, ...] = ()
    storages: tuple[str, ...] = ()
    bridges: tuple[str, ...] = ()
    max_cores: int = 4
    max_memory_mb: int = 8192
    max_disk_gb: int = 64


@dataclass(frozen=True)
class Settings:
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


def load_settings() -> Settings:
    api_key = os.environ.get("EXECUTOR_API_KEY", "")
    if len(api_key) < 32:
        raise RuntimeError("EXECUTOR_API_KEY must be set (at least 32 characters).")
    policy = Policy(
        node=os.environ.get("PVE_NODE", ""),
        pool=os.environ.get("AI_POOL", "ai-managed"),
        vmid_min=_int("AI_VMID_MIN", 1000),
        vmid_max=_int("AI_VMID_MAX", 1999),
        protected_vmids=tuple(int(v) for v in _list("PROTECTED_VMIDS")),
        lxc_templates=_list("ALLOWED_LXC_TEMPLATES"),
        isos=_list("ALLOWED_ISOS"),
        storages=_list("ALLOWED_STORAGES"),
        bridges=_list("ALLOWED_BRIDGES"),
        max_cores=_int("MAX_CORES", 4),
        max_memory_mb=_int("MAX_MEMORY_MB", 8192),
        max_disk_gb=_int("MAX_DISK_GB", 64),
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
    )
