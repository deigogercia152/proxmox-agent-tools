import ipaddress
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_HOSTNAME = r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$"


def _check_ip(value: str) -> str:
    if value != "dhcp" and ("/" not in value or ipaddress.ip_interface(value).version != 4):
        raise ValueError("ip must be 'dhcp' or an IPv4 CIDR such as 192.168.20.15/24")
    return value


def _check_gateway(value: str | None) -> str | None:
    if value is not None:
        ipaddress.IPv4Address(value)
    return value


class _Sizing(BaseModel):
    cores: int = Field(1, ge=1)
    memory_mb: int = Field(1024, ge=128)
    disk_gb: int = Field(8, ge=1)
    storage: str = Field(..., max_length=64)
    bridge: str = Field(..., max_length=32)
    vmid: int | None = Field(None, description="VMID from an approved dry-run plan; picked automatically when empty.")
    dry_run: bool = Field(False, description="Validate and return the plan without executing it.")


class ExtraNet(BaseModel):
    bridge: str = Field(..., max_length=32)
    ip: str = "dhcp"
    gateway: str | None = None
    firewall: bool = True

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str) -> str:
        return _check_ip(value)

    @field_validator("gateway")
    @classmethod
    def _gateway(cls, value: str | None) -> str | None:
        return _check_gateway(value)


class LxcDevice(BaseModel):
    path: str = Field(..., pattern=r"^/dev/[A-Za-z0-9/_-]{1,64}$")
    gid: int | None = Field(None, ge=0, le=65535)
    mode: str | None = Field(None, pattern=r"^0?[0-7]{3}$")


class CreateLxc(_Sizing):
    hostname: str = Field(..., pattern=_HOSTNAME)
    template: str = Field(..., max_length=255)
    ip: str = Field("dhcp", description="'dhcp' or an IPv4 CIDR such as 192.168.20.15/24.")
    gateway: str | None = None
    start: bool = True
    # Everything below is optional and checked against the policy (LXC_ALLOWED_*, ALLOWED_BRIDGES).
    extra_nets: list[ExtraNet] = Field(default_factory=list, max_length=3)
    features: list[str] = Field(default_factory=list, max_length=4)
    devices: list[LxcDevice] = Field(default_factory=list, max_length=4)
    timezone: str | None = Field(None, pattern=r"^(host|[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}|UTC)$")
    nameservers: list[str] = Field(default_factory=list, max_length=3)
    onboot: bool | None = None
    mounts: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("nameservers")
    @classmethod
    def _nameservers(cls, value: list[str]) -> list[str]:
        for server in value:
            ipaddress.IPv4Address(server)
        return value

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str) -> str:
        return _check_ip(value)

    @field_validator("gateway")
    @classmethod
    def _gateway(cls, value: str | None) -> str | None:
        return _check_gateway(value)

    @model_validator(mode="after")
    def _gateway_needs_static_ip(self):
        if self.gateway and self.ip == "dhcp":
            raise ValueError("gateway is only valid with a static ip")
        return self


class CreateVm(_Sizing):
    """Exactly one source: an installer ISO (special cases) or a cloud-init template (default)."""

    name: str = Field(..., pattern=_HOSTNAME)
    iso: str | None = Field(None, max_length=255)
    template: int | None = Field(None, ge=100, description="VMID of an allowlisted cloud-init template.")
    # Template-only fields: the ISO path has no cloud-init drive to carry them.
    ip: str | None = Field(None, description="'dhcp' (default) or an IPv4 CIDR such as 192.168.20.15/24.")
    gateway: str | None = None
    start: bool = True

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str | None) -> str | None:
        return None if value is None else _check_ip(value)

    @field_validator("gateway")
    @classmethod
    def _gateway(cls, value: str | None) -> str | None:
        return _check_gateway(value)

    @model_validator(mode="after")
    def _one_source(self):
        if (self.iso is None) == (self.template is None):
            raise ValueError("give exactly one of iso or template")
        if self.iso is not None and ({"ip", "gateway", "start"} & self.model_fields_set):
            raise ValueError("ip, gateway and start are only valid with a template")
        if self.gateway and self.ip in (None, "dhcp"):
            raise ValueError("gateway is only valid with a static ip")
        return self


class PowerAction(BaseModel):
    action: Literal["start", "shutdown", "stop", "reboot"]
    dry_run: bool = False


class GuestOptions(BaseModel):
    onboot: bool | None = Field(None, description="Start the guest when the host boots.")
    detach_iso: bool = Field(False, description="Eject the installer ISO from ide2 (VMs only).")
    delete_nic: str | None = Field(None, pattern=r"^net[0-9]$", description="NIC to remove, e.g. 'net1'.")
    cores: int | None = Field(None, ge=1)
    memory_mb: int | None = Field(None, ge=128)
    dry_run: bool = Field(False, description="Validate and return the plan without executing it.")
