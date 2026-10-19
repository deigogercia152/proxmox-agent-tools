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
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, params=None, headers=None):
        self.calls.append((method, url, params or {}))
        for prefix, response in self.routes.items():
            if url.startswith(prefix):
                return response
        return FakeResponse(404)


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
def test_parse_image_resolves_the_registry(image, expected):
    assert parse_image(image) == expected


@pytest.mark.parametrize("image", ["docker.io/a/b/c", "a/b/c", "quay.io/x/y", "Nginx", "a/../b", "nginx:latest", "x;id", ""])
def test_parse_image_refuses_other_registries_and_malformed_names(image):
    with pytest.raises(RegistryError):
        parse_image(image)


def test_docker_hub_tags_are_newest_first_with_digests():
    payload = {
        "results": [
            {"name": "1.35.2", "last_updated": "2026-09-01T00:00:00Z", "digest": "sha256:aaa"},
            {"name": "latest", "last_updated": "2026-09-01T00:00:00Z", "digest": "sha256:aaa"},
        ]
    }
    http = FakeHttp({HUB + "vaultwarden/repositories/server/tags": FakeResponse(200, payload)})
    result = RegistryReader(http).tags("vaultwarden/server", match="1.35", limit=5)
    assert result["tags"] == [
        {"tag": "1.35.2", "updated": "2026-09-01T00:00:00Z", "digest": "sha256:aaa"},
        {"tag": "latest", "updated": "2026-09-01T00:00:00Z", "digest": "sha256:aaa"},
    ]
    assert http.calls[0][2] == {"page_size": 5, "ordering": "last_updated", "name": "1.35"}


def test_docker_hub_digest_of_one_tag_and_missing_tags():
    http = FakeHttp({HUB + "library/repositories/nginx/tags/1.27": FakeResponse(200, {"digest": "sha256:bbb"})})
    reader = RegistryReader(http)
    assert reader.digest("nginx", "1.27") == {"image": "docker.io/library/nginx", "tag": "1.27", "digest": "sha256:bbb"}
    with pytest.raises(RegistryError, match="does not exist"):
        reader.digest("nginx", "9.99")


def test_ghcr_uses_an_anonymous_pull_token():
    http = FakeHttp(
        {
            "https://ghcr.io/token": FakeResponse(200, {"token": "t"}),
            "https://ghcr.io/v2/owner/app/tags/list": FakeResponse(200, {"tags": ["1.0", "1.1", "2.0-beta"]}),
            "https://ghcr.io/v2/owner/app/manifests/1.1": FakeResponse(200, headers={"Docker-Content-Digest": "sha256:ccc"}),
        }
    )
    reader = RegistryReader(http)
    assert [t["tag"] for t in reader.tags("ghcr.io/owner/app", match="1.")["tags"]] == ["1.1", "1.0"]
    assert reader.digest("ghcr.io/owner/app", "1.1")["digest"] == "sha256:ccc"
    assert http.calls[0][2] == {"scope": "repository:owner/app:pull"}


def test_unreachable_registry_is_reported_not_raised_as_a_crash():
    def broken(*args, **kwargs):
        raise OSError("network down")

    with pytest.raises(RegistryError, match="not reachable"):
        RegistryReader(broken).tags("nginx")
