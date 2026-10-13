from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .grants import MAX_HOURS, GrantStore
from .writer import InvalidNotePath, NoteError, NoteExists, NoteMissing, NoteWriter, StaleNote

_CHAT_ID = Field(..., min_length=1, max_length=128)


class GrantRequest(BaseModel):
    chat_id: str = _CHAT_ID
    hours: int = Field(8, ge=1, le=MAX_HOURS)


class CreateNote(BaseModel):
    chat_id: str = _CHAT_ID
    note: str = Field(..., max_length=512)
    content: str


class UpdateNote(CreateNote):
    expected_sha256: str = Field(..., min_length=64, max_length=64)


def build_router(writer: NoteWriter, grants: GrantStore) -> APIRouter:
    router = APIRouter(prefix="/docs", tags=["docs"])

    def _require_grant(chat_id: str) -> None:
        if not grants.is_active(chat_id):
            raise HTTPException(status_code=403, detail="Doc writes are not allowed in this chat yet.")

    def _guard(call):
        try:
            return call()
        except InvalidNotePath as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except NoteExists as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except NoteMissing as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except StaleNote as exc:
            raise HTTPException(
                status_code=409, detail={"message": str(exc), "current_sha256": exc.current_sha256}
            ) from exc
        except NoteError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/grants/{chat_id}")
    def get_grant(chat_id: str):
        return {"chat_id": chat_id, "expires_at": grants.expires_at(chat_id)}

    @router.post("/grants")
    def create_grant(body: GrantRequest):
        return {"chat_id": body.chat_id, "expires_at": grants.grant(body.chat_id, body.hours)}

    @router.delete("/grants/{chat_id}")
    def revoke_grant(chat_id: str):
        grants.revoke(chat_id)
        return {"chat_id": chat_id, "expires_at": None}

    @router.post("/notes")
    def create_note(body: CreateNote):
        _require_grant(body.chat_id)
        return _guard(lambda: writer.create(body.note, body.content))

    @router.put("/notes")
    def update_note(body: UpdateNote):
        _require_grant(body.chat_id)
        return _guard(lambda: writer.update(body.note, body.content, body.expected_sha256))

    return router
