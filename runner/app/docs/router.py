import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .grants import MAX_HOURS, GrantStore
from .moves import MAX_MOVES, Move, NoteMover
from .writer import MAX_BATCH, InvalidNotePath, NoteChange, NoteError, NoteExists, NoteMissing, NoteWriter, StaleNote

_CHAT_ID = Field(..., min_length=1, max_length=128)


class GrantRequest(BaseModel):
    chat_id: str = _CHAT_ID
    hours: int = Field(8, ge=1, le=MAX_HOURS)


class PreviewNote(BaseModel):
    note: str = Field(..., max_length=512)
    content: str


class CreateNote(PreviewNote):
    chat_id: str = _CHAT_ID
    # Set by the native tool only after the user approved the diff of a guidelines write.
    confirmed: bool = False


class UpdateNote(CreateNote):
    expected_sha256: str = Field(..., min_length=64, max_length=64)


class BatchItem(PreviewNote):
    # None creates the note; a sha256 updates exactly that version.
    expected_sha256: str | None = Field(None, min_length=64, max_length=64)


class NoteBatch(BaseModel):
    items: list[BatchItem] = Field(..., min_length=1, max_length=MAX_BATCH)
    chat_id: str = _CHAT_ID
    # Set by the native tool only after the user approved the diff of a batch that touches guidelines.
    confirmed: bool = False
    message: str = Field("", max_length=200)


class MoveItem(BaseModel):
    src: str = Field(..., max_length=512)
    dst: str = Field(..., max_length=512)


class MovePreview(BaseModel):
    # Either explicit moves, or notes to archive under <docs>/archivo/<today>/.
    moves: list[MoveItem] = Field(default_factory=list, max_length=MAX_MOVES)
    archive: list[str] = Field(default_factory=list, max_length=MAX_MOVES)


class MoveNotes(BaseModel):
    moves: list[MoveItem] = Field(..., min_length=1, max_length=MAX_MOVES)
    chat_id: str = _CHAT_ID
    confirmed: bool = False
    message: str = Field("", max_length=200)


def build_router(writer: NoteWriter, grants: GrantStore, guidelines_folder: str = "buenas-practicas") -> APIRouter:
    router = APIRouter(prefix="/docs", tags=["docs"])

    def _require(note: str, chat_id: str, confirmed: bool) -> None:
        folder = _guard(lambda: writer.folder_of(note))
        if folder == guidelines_folder:
            if not confirmed:
                raise HTTPException(
                    status_code=403, detail=f"Writes to {guidelines_folder}/ need the user's confirmation of the diff."
                )
        elif not grants.is_active(chat_id):
            raise HTTPException(status_code=403, detail="Doc writes are not allowed in this chat yet.")

    def _require_permission(body: CreateNote) -> None:
        _require(body.note, body.chat_id, body.confirmed)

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

    mover = NoteMover(writer)

    def _moves(body: MovePreview) -> list[Move]:
        if bool(body.moves) == bool(body.archive):
            raise HTTPException(status_code=422, detail="Give either moves or archive.")
        if body.archive:
            return _guard(lambda: mover.archive_moves(body.archive, time.strftime("%Y-%m-%d")))
        return [Move(m.src, m.dst) for m in body.moves]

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

    @router.post("/preview")
    def preview_note(body: PreviewNote):
        """Validate a write and return its diff; writes nothing."""
        result = _guard(lambda: writer.preview(body.note, body.content))
        return {**result, "needs_diff_confirmation": result["folder"] == guidelines_folder}

    @router.post("/notes")
    def create_note(body: CreateNote):
        _require_permission(body)
        return _guard(lambda: writer.create(body.note, body.content, author=f"chat {body.chat_id}"))

    @router.put("/notes")
    def update_note(body: UpdateNote):
        _require_permission(body)
        return _guard(lambda: writer.update(body.note, body.content, body.expected_sha256, author=f"chat {body.chat_id}"))

    @router.post("/batch")
    def write_batch(body: NoteBatch):
        """Write every note of the batch or none, in one history commit."""
        for item in body.items:
            _require(item.note, body.chat_id, body.confirmed)
        changes = [NoteChange(i.note, i.content, i.expected_sha256) for i in body.items]
        return _guard(lambda: writer.apply_batch(changes, author=f"chat {body.chat_id}", message=body.message))

    @router.post("/moves/preview")
    def preview_moves(body: MovePreview):
        """The moves (archive resolved to its destinations) and every note whose links change; writes nothing."""
        summary = _guard(lambda: mover.summary(mover.plan(_moves(body))))
        return {**summary, "needs_diff_confirmation": guidelines_folder in summary["folders"]}

    @router.post("/moves")
    def move_notes(body: MoveNotes):
        """Move the notes and rewrite the links to them, all or nothing, in one history commit."""
        moves = [Move(m.src, m.dst) for m in body.moves]
        folders = _guard(lambda: mover.plan(moves))["folders"]
        if guidelines_folder in folders and not body.confirmed:
            raise HTTPException(status_code=403, detail=f"Moves touching {guidelines_folder}/ need the user's confirmation.")
        if any(f != guidelines_folder for f in folders) and not grants.is_active(body.chat_id):
            raise HTTPException(status_code=403, detail="Doc writes are not allowed in this chat yet.")
        return _guard(lambda: mover.apply(moves, author=f"chat {body.chat_id}", message=body.message))

    return router
