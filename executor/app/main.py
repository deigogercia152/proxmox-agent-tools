"""Write side of Infra-Brain. Never registered in Open WebUI as a tool server.

Only the Open WebUI native tool (openwebui/infra_brain_actions.py) calls it, with
EXECUTOR_API_KEY stored in its Valves, and only after the human confirmed in the UI.
"""

from fastapi import Depends, FastAPI

from .core.config import Settings, load_settings
from .core.security import bearer_key_guard
from .docs import router as docs_router
from .docs.grants import GrantStore
from .docs.writer import NoteWriter


def create_app(settings: Settings | None = None, grants: GrantStore | None = None) -> FastAPI:
    settings = settings or load_settings()

    app = FastAPI(
        title="Infra-Brain Executor",
        version="1.0.0",
        dependencies=[Depends(bearer_key_guard(settings.api_key))],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(docs_router.build_router(NoteWriter(settings.docs_dir), grants or GrantStore()))
    return app
