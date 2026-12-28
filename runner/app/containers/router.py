from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..inventory.targets import ForbiddenTarget, InventoryError, UnknownTarget
from .service import ContainerBusy, ContainerFailed, ContainerNotFound, ContainerRefused, ContainerService


class RestartBody(BaseModel):
    target: str = Field(..., min_length=1, max_length=64)
    container: str = Field(..., min_length=1, max_length=128)
    dry_run: bool = False


def build_router(containers: ContainerService | None) -> APIRouter:
    router = APIRouter(prefix="/containers", tags=["containers"])

    @router.post("/restart")
    def restart(body: RestartBody):
        if containers is None:
            raise HTTPException(status_code=503, detail="Container restarts are not set up on this runner.")
        try:
            return containers.restart(body.target, body.container, body.dry_run)
        except (ValueError, InventoryError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (UnknownTarget, ContainerNotFound) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ForbiddenTarget, ContainerRefused) as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ContainerBusy as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ContainerFailed as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return router
