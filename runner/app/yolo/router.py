from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .service import MAX_COMMAND, MAX_FILE, YoloRefused, YoloService


class ExecBody(BaseModel):
    target: str = Field(..., min_length=1, max_length=64)
    command: str = Field(..., min_length=1, max_length=MAX_COMMAND)


class WriteBody(BaseModel):
    target: str = Field(..., min_length=1, max_length=64)
    path: str = Field(..., min_length=2, max_length=256)
    content: str = Field(..., max_length=MAX_FILE)


def build_router(yolo: YoloService | None) -> APIRouter:
    """No route here can switch Yolo on, extend it or clear its log: only the user's ib-yolo can."""
    router = APIRouter(prefix="/yolo", tags=["yolo"])

    def service() -> YoloService:
        if yolo is None:
            raise HTTPException(status_code=503, detail="Yolo mode is not set up on this runner (YOLO_STATE_FILE).")
        return yolo

    def _guard(call):
        try:
            return call()
        except YoloRefused as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @router.get("")
    def status():
        return service().state() if yolo is not None else {"active": False, "configured": False}

    @router.post("/exec")
    def run(body: ExecBody):
        return _guard(lambda: service().exec(body.target, body.command))

    @router.post("/write")
    def write(body: WriteBody):
        return _guard(lambda: service().write_file(body.target, body.path, body.content))

    return router
