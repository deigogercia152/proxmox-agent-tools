from fastapi import APIRouter, HTTPException, Query

from ..core.config import Settings
from .reader import VaultNotFound, VaultError, list_notes, read_note, search_notes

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
        Search the Home Lab documentation (services, incidents, deployments). Returns whole notes, so prefer
        list_notes with a narrow prefix and read_note. Archived notes are left out; list_notes and read_note reach them.
        Results can be truncated (a cut note has no sha256); use read_note to get a full note before editing it.
        """
        # Alphabetically archivo/ comes first: it would use up the output cap before the current notes.
        return _guard(lambda: search_notes(settings.vault_dir, settings.docs_folder, topic, skip="archivo"))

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

    @router.get("/list_notes", operation_id="list_notes", summary="List vault notes without their content")
    def list_notes_tool(
        prefix: str = Query(
            "", max_length=512, description="Folder or note path, e.g. 'documentacion/maquinas'. Empty for every note."
        ),
        details: bool = Query(
            False,
            description="Also the title, frontmatter (tipo, estado, fecha, maquinas, tags) and outgoing [[links]] "
            "of each note: an index to choose which notes to open.",
        ),
    ):
        """
        Every note under a prefix with its path, sha256, modification time and size, never its content.
        Use it (with details=true as the index of the vault) before opening notes with read_note, and to get
        the sha256 an update or a move needs.
        """
        return _guard(lambda: list_notes(settings.vault_dir, settings.folders, prefix, details))

    return router
