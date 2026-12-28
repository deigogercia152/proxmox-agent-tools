"""Read container image tags and digests from public registries, so plans pin images that exist.

Only Docker Hub and ghcr.io, anonymously: no credentials ever leave this server.
"""

from __future__ import annotations

import re
from typing import Any, Callable

TIMEOUT_SECONDS = 10
MAX_TAGS = 100
GHCR_PAGE_SIZE = 1000  # the most ghcr.io returns per page
GHCR_MAX_PAGES = 60  # immich-server had 35 pages (about 12 s) in 2026-11
_NAME = re.compile(r"[a-z0-9]+([._-][a-z0-9]+)*(/[a-z0-9]+([._-][a-z0-9]+)*){0,2}")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_MANIFESTS = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)

Http = Callable[..., Any]  # (method, url, params=, headers=) -> response with status_code, headers, json()


class RegistryError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status


def parse_image(image: str) -> tuple[str, str]:
    """'nginx' -> ('docker.io', 'library/nginx'); 'ghcr.io/o/r' -> ('ghcr.io', 'o/r'). Tags go apart."""
    registry, _, rest = image.partition("/")
    if registry in ("docker.io", "ghcr.io"):
        repo = rest
    elif "." in registry or ":" in registry:
        raise RegistryError(422, "Only Docker Hub and ghcr.io images are supported")
    else:
        registry, repo = "docker.io", image
    if not _NAME.fullmatch(repo):
        raise RegistryError(422, f"Invalid image name {image!r}; give the tag separately, without ':'")
    if registry == "docker.io" and "/" not in repo:
        repo = f"library/{repo}"
    if registry == "docker.io" and repo.count("/") != 1:
        raise RegistryError(422, f"Docker Hub images are '<namespace>/<name>': {image!r}")
    return registry, repo


def _check_tag(value: str, label: str) -> str:
    if not _TAG.fullmatch(value):
        raise RegistryError(422, f"Invalid {label} {value!r}")
    return value


def _version_key(tag: str) -> list[tuple[int, Any]]:
    """Natural order, so '1.10' sorts after '1.9'."""
    return [(0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"(\d+)", tag) if p]


def _default_http(method: str, url: str, params=None, headers=None):
    import requests  # imported here so the tests run without it

    return requests.request(method, url, params=params, headers=headers, timeout=TIMEOUT_SECONDS)


class RegistryReader:
    def __init__(self, http: Http = _default_http):
        self._http = http

    def _get(self, method: str, url: str, params=None, headers=None):
        try:
            return self._http(method, url, params=params, headers=headers)
        except Exception as exc:  # network, DNS, TLS: the registry is simply not reachable
            raise RegistryError(502, f"The registry is not reachable: {type(exc).__name__}") from exc

    def _ghcr_headers(self, repo: str) -> dict[str, str]:
        resp = self._get("GET", "https://ghcr.io/token", params={"scope": f"repository:{repo}:pull"})
        if resp.status_code != 200:
            raise RegistryError(404, f"ghcr.io/{repo} is not public or does not exist")
        return {"Authorization": f"Bearer {resp.json().get('token', '')}"}

    def tags(self, image: str, match: str | None = None, limit: int = 20) -> dict[str, Any]:
        registry, repo = parse_image(image)
        limit = max(1, min(int(limit), MAX_TAGS))
        if match:
            _check_tag(match, "match")
        if registry == "docker.io":
            namespace, name = repo.split("/", 1)
            params: dict[str, Any] = {"page_size": limit, "ordering": "last_updated"}
            if match:
                params["name"] = match
            resp = self._get("GET", f"https://hub.docker.com/v2/namespaces/{namespace}/repositories/{name}/tags", params)
            if resp.status_code != 200:
                raise RegistryError(404, f"docker.io/{repo} was not found on Docker Hub")
            tags = [
                {"tag": r.get("name"), "updated": r.get("last_updated"), "digest": r.get("digest")}
                for r in resp.json().get("results", [])
            ]
            order = "newest first"
        else:
            names, complete = self._ghcr_tag_names(repo)
            names = [t for t in names if not match or match in t]
            tags = [{"tag": t} for t in sorted(names, key=_version_key, reverse=True)[:limit]]
            order = "highest version first (ghcr.io has no dates; use image_digest to pin one)"
            if not complete:
                order += f"; only the first {GHCR_MAX_PAGES * GHCR_PAGE_SIZE} tags in name order were read"
        return {"image": f"{registry}/{repo}", "order": order, "tags": tags}

    def _ghcr_tag_names(self, repo: str) -> tuple[list[str], bool]:
        """Every tag, following the pagination: ghcr.io pages in name order, so new versions come last."""
        headers = self._ghcr_headers(repo)
        names: list[str] = []
        for _ in range(GHCR_MAX_PAGES):
            params: dict[str, Any] = {"n": GHCR_PAGE_SIZE}
            if names:
                params["last"] = names[-1]
            resp = self._get("GET", f"https://ghcr.io/v2/{repo}/tags/list", params, headers)
            if resp.status_code != 200:
                raise RegistryError(404, f"ghcr.io/{repo} was not found")
            page = resp.json().get("tags") or []
            names += page
            if not page or 'rel="next"' not in resp.headers.get("Link", ""):
                return names, True
        return names, False

    def digest(self, image: str, tag: str) -> dict[str, Any]:
        registry, repo = parse_image(image)
        _check_tag(tag, "tag")
        if registry == "docker.io":
            namespace, name = repo.split("/", 1)
            resp = self._get("GET", f"https://hub.docker.com/v2/namespaces/{namespace}/repositories/{name}/tags/{tag}")
            found = resp.json().get("digest") if resp.status_code == 200 else None
        else:
            headers = {**self._ghcr_headers(repo), "Accept": _MANIFESTS}
            resp = self._get("HEAD", f"https://ghcr.io/v2/{repo}/manifests/{tag}", headers=headers)
            found = resp.headers.get("Docker-Content-Digest") if resp.status_code == 200 else None
        if not found:
            raise RegistryError(404, f"{registry}/{repo}:{tag} does not exist")
        return {"image": f"{registry}/{repo}", "tag": tag, "digest": found}
