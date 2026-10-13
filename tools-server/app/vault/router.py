from fastapi import APIRouter, HTTPException, Query

from ..core.config import Settings
from .reader import VaultNotFound, VaultError, read_note, search_markdown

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
        return _guard(lambda: search_markdown(settings.guidelines_dir, topic))

    @router.get("/read_docs", operation_id="read_docs", summary="Search Home Lab documentation")
    def read_docs(topic: str = _TOPIC):
        """
        Search the Home Lab documentation (services, incidents, deployments).
        Results can be truncated; use read_doc_note to get a full note before editing it.
        """
        return _guard(lambda: search_markdown(settings.docs_dir, topic))

    @router.get("/read_doc_note", operation_id="read_doc_note", summary="Read one full documentation note")
    def read_doc_note(
        note: str = Query(..., max_length=512, description="Vault-relative path, e.g. 'services/nginx.md'."),
    ):
        """
        Read one complete note with its sha256. Pass that sha256 to the update tool:
        an update is rejected if the note changed since you read it.
        """
        return _guard(lambda: read_note(settings.docs_dir, note))

    return router
