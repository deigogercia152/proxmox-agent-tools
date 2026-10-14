from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..inventory.targets import ForbiddenTarget, InventoryError, UnknownTarget
from .ib_diag import CatalogError
from .service import CatalogService
from .transport import TransportError


class ReadRequest(BaseModel):
    target: str = Field(..., min_length=1, max_length=64)
    operation: str = Field(..., min_length=1, max_length=64)
    args: dict[str, str | int] = Field(default_factory=dict)


def build_router(catalog: CatalogService | None) -> APIRouter:
    router = APIRouter(prefix="/catalog", tags=["catalog"])

    def service() -> CatalogService:
        if catalog is None:
            raise HTTPException(status_code=503, detail="The read catalog is not configured")
        return catalog

    def _guard(call) -> Any:
        try:
            return call()
        except (CatalogError, InventoryError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except UnknownTarget as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ForbiddenTarget as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except TransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("")
    def describe():
        return _guard(lambda: service().describe())

    @router.post("/run")
    def run(body: ReadRequest):
        return _guard(lambda: service().run(body.target, body.operation, body.args))

    return router
