import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    api_key: str
    vault_dir: Path
    docs_folder: str = "documentacion"
    guidelines_folder: str = "buenas-practicas"
    pve_host: str = ""
    pve_user: str = ""
    pve_token_name: str = ""
    pve_token_value: str = ""
    pve_verify_ssl: bool | str = True
    # Runner read catalog (logs, docker, disks...). Empty disables those tools.
    runner_url: str = ""
    runner_read_key: str = ""

    @property
    def folders(self) -> tuple[str, ...]:
        return (self.docs_folder, self.guidelines_folder)


def _verify_ssl(raw: str) -> bool | str:
    """'true'/'false' or a path to a CA bundle for the Proxmox certificate."""
    lowered = raw.strip().lower()
    if lowered in ("", "true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return raw


def load_settings() -> Settings:
    api_key = os.environ.get("TOOLS_API_KEY", "")
    if len(api_key) < 32:
        raise RuntimeError("TOOLS_API_KEY must be set (at least 32 characters).")
    return Settings(
        api_key=api_key,
        vault_dir=Path(os.environ.get("VAULT_DIR", "/data/vault")),
        docs_folder=os.environ.get("DOCS_FOLDER", "documentacion"),
        guidelines_folder=os.environ.get("GUIDELINES_FOLDER", "buenas-practicas"),
        pve_host=os.environ.get("PVE_HOST", ""),
        pve_user=os.environ.get("PVE_USER", ""),
        pve_token_name=os.environ.get("PVE_TOKEN_NAME", ""),
        pve_token_value=os.environ.get("PVE_TOKEN_VALUE", ""),
        pve_verify_ssl=_verify_ssl(os.environ.get("PVE_VERIFY_SSL", "true")),
        runner_url=os.environ.get("RUNNER_URL", ""),
        runner_read_key=os.environ.get("RUNNER_READ_KEY", ""),
    )
