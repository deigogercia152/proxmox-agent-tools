import ipaddress
from typing import Literal

from pydantic import BaseModel, Field, field_validator

_HOSTNAME = r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"


class _Sizing(BaseModel):
    cores: int = Field(1, ge=1)
    memory_mb: int = Field(1024, ge=128)
    disk_gb: int = Field(8, ge=1)
    storage: str = Field(..., max_length=64)
    bridge: str = Field(..., max_length=32)
    dry_run: bool = Field(False, description="Validate and return the plan without executing it.")


class CreateLxc(_Sizing):
    hostname: str = Field(..., pattern=_HOSTNAME)
    template: str = Field(..., max_length=255)
    ip: str = Field("dhcp", description="'dhcp' or a CIDR such as 192.168.20.15/24.")
    gateway: str | None = None
    start: bool = True

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str) -> str:
        if value != "dhcp":
            ipaddress.ip_interface(value)
        return value

    @field_validator("gateway")
    @classmethod
    def _gateway(cls, value: str | None) -> str | None:
        if value is not None:
            ipaddress.ip_address(value)
        return value


class CreateVm(_Sizing):
    name: str = Field(..., pattern=_HOSTNAME)
    iso: str = Field(..., max_length=255)


class PowerAction(BaseModel):
    action: Literal["start", "shutdown", "stop", "reboot"]
    dry_run: bool = False
