import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .service import EnrollError, EnrollRequest, EnrollService

log = logging.getLogger("runner.enroll")


class EnrollBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=63)
    vmid: int = Field(..., ge=100)
    address: str | None = Field(
        None, max_length=15, description="IPv4 the runner SSHes to, or 'auto' to read it from Proxmox. Required for a VM."
    )
    groups: list[str] = Field(default_factory=list, max_length=10)
    read_user: str | None = Field(None, max_length=32)
    write_user: str | None = Field(None, max_length=32)
    dry_run: bool = True


def build_router(service: EnrollService | None) -> APIRouter:
    router = APIRouter(prefix="/enroll", tags=["enroll"])

    @router.post("")
    def enroll(body: EnrollBody):
        if service is None:
            raise HTTPException(status_code=503, detail="Enrollment needs the Proxmox API (PVE_HOST)")
        try:
            return service.enroll(EnrollRequest(**{**body.model_dump(), "groups": tuple(body.groups)}))
        except EnrollError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:  # proxmoxer/ssh errors must not leak internals
            log.exception("Enrollment failed")
            raise HTTPException(status_code=502, detail="Enrollment failed; see the runner log") from exc

    return router
