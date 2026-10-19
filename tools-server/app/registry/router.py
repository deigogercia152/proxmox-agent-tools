from fastapi import APIRouter, HTTPException, Query

from .reader import RegistryError, RegistryReader

_IMAGE = Query(
    ...,
    max_length=200,
    description="Image without tag: 'nginx', 'vaultwarden/server' or 'ghcr.io/owner/name'. Docker Hub and ghcr.io only.",
)


def build_router(reader: RegistryReader) -> APIRouter:
    router = APIRouter(prefix="/tools", tags=["registry"])

    def _guard(call):
        try:
            return call()
        except RegistryError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @router.get("/image_tags", operation_id="image_tags", summary="Tags of a container image in its registry")
    def image_tags(
        image: str = _IMAGE,
        match: str | None = Query(None, max_length=128, description="Only tags containing this text, e.g. '1.35'."),
        limit: int = Query(20, ge=1, le=100),
    ):
        """
        Real tags of an image, so a plan never pins a version from memory. Call it BEFORE proposing a plan
        that runs a container, pick a stable version tag (not 'latest'), then confirm it with image_digest.
        """
        return _guard(lambda: reader.tags(image, match, limit))

    @router.get("/image_digest", operation_id="image_digest", summary="Check that an image tag exists and get its digest")
    def image_digest(image: str = _IMAGE, tag: str = Query(..., max_length=128, description="Tag, e.g. '1.35.2'.")):
        """Fails with 404 if the tag does not exist. Pin the image as '<image>:<tag>@<digest>' in compose files."""
        return _guard(lambda: reader.digest(image, tag))

    return router
