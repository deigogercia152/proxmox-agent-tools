from fastapi import APIRouter, HTTPException, Query

from ..core.config import Settings
from .reader import VaultNotFound, VaultError, read_note, search_notes

_TOPIC = Query("", description="Topic or keyword to search. Empty to read everything.")


def build_router(settings: Settings) -> APIRouter:
    router = APIRouter(prefix="/tools", tags=["vault"])

    def _guard(call):
        try:
            return call()
        except VaultNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except VaultError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/read_guidelines", operation_id="read_guidelines", summary="Read best practices")
    def read_guidelines(topic: str = _TOPIC):
        """
        Read the user's infrastructure best practices (read-only).
        You MUST use this tool BEFORE proposing any infrastructure configuration.
        """
        return _guard(lambda: search_notes(settings.vault_dir, settings.guidelines_folder, topic))

    @router.get("/read_docs", operation_id="read_docs", summary="Search Home Lab documentation")
    def read_docs(topic: str = _TOPIC):
        """
        Search the Home Lab documentation (services, incidents, deployments).
        Results can be truncated; use read_note to get a full note before editing it.
        """
        return _guard(lambda: search_notes(settings.vault_dir, settings.docs_folder, topic))

    @router.get("/read_note", operation_id="read_note", summary="Read one full vault note (.md or .canvas)")
    def read_note_tool(
        note: str = Query(
            ...,
            max_length=512,
            description="Vault-relative path starting with its folder, e.g. 'documentacion/services/nginx.md'.",
        ),
    ):
        """
        Read one complete note (.md or .canvas) with its sha256. Use the same path and sha256
        with the update tool: an update is rejected if the note changed since you read it.
        """
        return _guard(lambda: read_note(settings.vault_dir, settings.folders, note))

    return router
