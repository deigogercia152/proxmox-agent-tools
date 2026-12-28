from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..inventory.targets import InventoryError
from .service import PlanConflict, PlanInput, PlanNotFound, PlanRejected, PlanService


class HealthCheck(BaseModel):
    target: str = Field(..., max_length=64)
    port: int = Field(..., ge=1, le=65535)
    path: str = Field("/", max_length=256)
    # One of the target's own addresses, for services not bound to loopback.
    host: str | None = Field(None, max_length=15)
    expect_status: int = Field(200, ge=100, le=599)


class ProposePlan(BaseModel):
    title: str = Field(..., min_length=3, max_length=120)
    # The whole playbook, or empty with `patch` (a unified diff over the playbook of `revises`).
    playbook: str = Field("", max_length=200_000)
    patch: str | None = Field(None, max_length=200_000)
    doc_mode: str = Field("auto", pattern=r"^(auto|create|update|append_section)$")
    doc_on_failure: bool = False
    files: dict[str, str] = Field(default_factory=dict, max_length=50)
    doc_note: str | None = Field(None, max_length=512)
    doc_content: str | None = Field(None, max_length=200_000)
    phase: str | None = Field(None, pattern=r"^\d{1,2}/\d{1,2}$")
    revises: str | None = Field(None, pattern=r"^[0-9a-f]{16}$")
    health_checks: list[HealthCheck] = Field(default_factory=list, max_length=20)


class Approve(BaseModel):
    hash: str = Field(..., min_length=64, max_length=64)


def build_router(plans: PlanService | None) -> APIRouter:
    router = APIRouter(prefix="/plans", tags=["plans"])

    def service() -> PlanService:
        if plans is None:
            raise HTTPException(status_code=503, detail="Plans are not configured")
        return plans

    def _guard(call) -> Any:
        try:
            return call()
        except PlanRejected as exc:
            raise HTTPException(status_code=422, detail={"errors": exc.errors}) from exc
        except InventoryError as exc:
            raise HTTPException(status_code=422, detail={"errors": [str(exc)]}) from exc
        except PlanNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PlanConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("")
    def propose(body: ProposePlan):
        return _guard(lambda: service().propose(PlanInput(**body.model_dump())))

    @router.get("/active")
    def active():
        """Plans applying or rolling back right now, with the targets they lock."""
        return {"plans": _guard(lambda: service().active())}

    @router.get("/{plan_id}")
    def get(plan_id: str):
        return _guard(lambda: service().get(plan_id))

    @router.post("/{plan_id}/approve")
    def approve(plan_id: str, body: Approve):
        return _guard(lambda: service().approve(plan_id, body.hash))

    @router.get("/{plan_id}/rollback")
    def rollback_preview(plan_id: str):
        return _guard(lambda: service().rollback_preview(plan_id))

    @router.post("/{plan_id}/rollback")
    def rollback(plan_id: str, body: Approve):
        return _guard(lambda: service().rollback(plan_id, body.hash))

    @router.post("/{plan_id}/cancel")
    def cancel(plan_id: str):
        return _guard(lambda: service().cancel(plan_id))

    @router.post("/{plan_id}/reject")
    def reject(plan_id: str):
        return _guard(lambda: service().reject(plan_id))

    return router
