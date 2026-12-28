from urllib.parse import urlparse

import pytest

from app.registry.reader import RegistryError, RegistryReader, parse_image


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code = status
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeHttp:
    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def __call__(self, method, url, params=None, headers=None):
        self.calls.append({"method": method, "url": url, "params": params or {}, "headers": headers or {}})
        for prefix, response in self.routes.items():
            if url.startswith(prefix):
                return response
        return FakeResponse(404)

    def hosts(self):
        return {urlparse(c["url"]).hostname for c in self.calls}


HUB = "https://hub.docker.com/v2/namespaces/"


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("nginx", ("docker.io", "library/nginx")),
        ("vaultwarden/server", ("docker.io", "vaultwarden/server")),
        ("docker.io/vaultwarden/server", ("docker.io", "vaultwarden/server")),
        ("ghcr.io/home-assistant/home-assistant", ("ghcr.io", "home-assistant/home-assistant")),
    ],
)
def test_parse_image_resolves_docker_hub_and_ghcr(image, expected):
    assert parse_image(image) == expected


@pytest.mark.parametrize("image", ["docker.io/a/b/c", "a/b/c", "quay.io/x/y", "Nginx", "a/../b", "nginx:latest", "x;id", ""])
def test_parse_image_refuses_other_registries_and_malformed_names(image):
    with pytest.raises(RegistryError):
        parse_image(image)


@pytest.mark.parametrize("tag", ["../x", "1.0;id", "a b", "-flag", ""])
def test_malformed_tags_are_refused_before_any_request(tag):
    http = FakeHttp()
    with pytest.raises(RegistryError):
        RegistryReader(http).digest("nginx", tag)
    assert http.calls == []


def test_docker_hub_tags_are_requested_newest_first_with_the_filter():
    payload = {"results": [{"name": "1.35.2", "last_updated": "2026-09-01T00:00:00Z", "digest": "sha256:aaa"}]}
    http = FakeHttp({HUB + "vaultwarden/repositories/server/tags": FakeResponse(200, payload)})

    result = RegistryReader(http).tags("vaultwarden/server", match="1.35", limit=5)

    assert result["tags"][0]["tag"] == "1.35.2"
    assert result["tags"][0]["digest"] == "sha256:aaa"
    params = http.calls[0]["params"]
    assert params["ordering"] == "last_updated" and params["name"] == "1.35" and params["page_size"] == 5
    assert http.hosts() == {"hub.docker.com"}


def test_docker_hub_digest_of_an_existing_tag_and_404_for_a_missing_one():
    http = FakeHttp({HUB + "library/repositories/nginx/tags/1.27": FakeResponse(200, {"digest": "sha256:bbb"})})
    reader = RegistryReader(http)

    assert reader.digest("nginx", "1.27")["digest"] == "sha256:bbb"
    with pytest.raises(RegistryError) as missing:
        reader.digest("nginx", "9.99")
    assert missing.value.status == 404
    assert http.hosts() == {"hub.docker.com"}


def test_ghcr_uses_an_anonymous_pull_token_and_sorts_versions_naturally():
    http = FakeHttp(
        {
            "https://ghcr.io/token": FakeResponse(200, {"token": "t"}),
            "https://ghcr.io/v2/owner/app/tags/list": FakeResponse(200, {"tags": ["1.9", "1.10", "2.0-beta"]}),
            "https://ghcr.io/v2/owner/app/manifests/1.10": FakeResponse(
                200, headers={"Docker-Content-Digest": "sha256:ccc"}
            ),
        }
    )
    reader = RegistryReader(http)

    assert [t["tag"] for t in reader.tags("ghcr.io/owner/app", match="1.")["tags"]] == ["1.10", "1.9"]
    assert reader.digest("ghcr.io/owner/app", "1.10")["digest"] == "sha256:ccc"
    token_calls = [c for c in http.calls if c["url"] == "https://ghcr.io/token"]
    assert all(c["params"] == {"scope": "repository:owner/app:pull"} for c in token_calls)
    registry_calls = [c for c in http.calls if "/v2/" in c["url"]]
    assert all(c["headers"]["Authorization"] == "Bearer t" for c in registry_calls)
    assert http.hosts() == {"ghcr.io"}


def test_ghcr_follows_the_pagination_so_the_newest_versions_are_found():
    pages = {
        None: FakeResponse(200, {"tags": ["commit-a", "v1.9"]}, {"Link": '</v2/o/a/tags/list?last=v1.9>; rel="next"'}),
        "v1.9": FakeResponse(200, {"tags": ["v3.4.1", "v3.4.2"]}),
    }
    calls = []

    def http(method, url, params=None, headers=None):
        if url == "https://ghcr.io/token":
            return FakeResponse(200, {"token": "t"})
        calls.append(params)
        return pages[params.get("last")]

    result = RegistryReader(http).tags("ghcr.io/o/a", match="v3.4")

    assert [t["tag"] for t in result["tags"]] == ["v3.4.2", "v3.4.1"]
    assert [c.get("last") for c in calls] == [None, "v1.9"]
    assert "only the first" not in result["order"]


def test_ghcr_pagination_stops_at_the_page_cap_and_says_so(monkeypatch):
    monkeypatch.setattr("app.registry.reader.GHCR_MAX_PAGES", 2)
    calls = []

    def http(method, url, params=None, headers=None):
        if url == "https://ghcr.io/token":
            return FakeResponse(200, {"token": "t"})
        calls.append(params)
        return FakeResponse(200, {"tags": [f"t{len(calls)}"]}, {"Link": '<next>; rel="next"'})

    result = RegistryReader(http).tags("ghcr.io/o/a")

    assert len(calls) == 2
    assert [t["tag"] for t in result["tags"]] == ["t2", "t1"]
    assert "only the first" in result["order"]


def test_unreachable_registry_is_a_502_registry_error():
    def broken(*args, **kwargs):
        raise OSError("network down")

    with pytest.raises(RegistryError) as error:
        RegistryReader(broken).tags("nginx")
    assert error.value.status == 502
