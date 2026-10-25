"""Doc notes: preview_doc_note (runner diff + token), then create/update with the same arguments."""

PREVIEW = ("POST", "/docs/preview")
GRANTS = ("POST", "/docs/grants")
DOC = {"file": "documentacion/a.md", "needs_diff_confirmation": False, "diff": "+x"}
GUIDE = {"file": "buenas-practicas/docker.md", "needs_diff_confirmation": True, "diff": "+use pinned tags"}


def preview(h, payload, **args):
    h.runner.responses[PREVIEW] = (200, payload)
    return h.call("preview_doc_note", **args)


def test_preview_returns_the_runner_diff_and_whether_it_is_a_guideline(h):
    result = preview(h, GUIDE, note="buenas-practicas/docker.md", content="x")
    assert result["ok"] is True and result["token"]
    assert "+use pinned tags" in result["diff"]
    assert result["guidelines"] is True
    assert ("POST", "/docs/notes") not in h.runner.requests()
    assert preview(h, DOC, note="documentacion/a.md", content="x")["guidelines"] is False


def test_invalid_path_is_reported_without_token_or_write(h):
    h.runner.responses[PREVIEW] = (422, {"detail": "It must start with one of: documentacion/, buenas-practicas/"})
    result = h.call("preview_doc_note", note="a.md", content="x")
    assert result["ok"] is False and "token" not in result
    assert h.runner.requests() == [PREVIEW]


def test_normal_doc_write_creates_the_grant_then_writes_without_confirmed(h):
    token = preview(h, DOC, note="documentacion/a.md", content="x")["token"]
    result = h.call("create_doc_note", note="documentacion/a.md", content="x", token=token)
    assert result["ok"] is True
    (grant,) = h.runner.bodies(*GRANTS)
    assert grant["chat_id"] == "claude-code" and grant["hours"] == 8
    (write,) = h.runner.bodies("POST", "/docs/notes")
    assert write["note"] == "documentacion/a.md" and write["chat_id"] == "claude-code"
    assert "confirmed" not in write
    assert h.runner.requests().index(GRANTS) < h.runner.requests().index(("POST", "/docs/notes"))


def test_guideline_write_sends_confirmed_with_a_valid_token_and_no_grant(h):
    token = preview(h, GUIDE, note="buenas-practicas/docker.md", content="x")["token"]
    h.call("create_doc_note", note="buenas-practicas/docker.md", content="x", token=token)
    (write,) = h.runner.bodies("POST", "/docs/notes")
    assert write["confirmed"] is True
    assert GRANTS not in h.runner.requests()  # a chat grant never covers guidelines


def test_guideline_write_without_a_valid_token_sends_nothing(h):
    preview(h, GUIDE, note="buenas-practicas/docker.md", content="x")
    result = h.call("create_doc_note", note="buenas-practicas/docker.md", content="x", token="forged")
    assert result["ok"] is False
    assert ("POST", "/docs/notes") not in h.runner.requests()


def test_update_uses_put_with_the_expected_sha(h):
    sha = "0" * 64
    token = preview(h, DOC, note="documentacion/a.md", content="y", expected_sha256=sha)["token"]
    assert h.call("update_doc_note", note="documentacion/a.md", content="y", expected_sha256=sha, token=token)["ok"] is True
    (write,) = h.runner.bodies("PUT", "/docs/notes")
    assert write["expected_sha256"] == sha and write["content"] == "y"


def test_doc_token_for_other_content_is_refused(h):
    token = preview(h, DOC, note="documentacion/a.md", content="x")["token"]
    result = h.call("create_doc_note", note="documentacion/a.md", content="other", token=token)
    assert result["ok"] is False
    assert ("POST", "/docs/notes") not in h.runner.requests()


def test_create_token_does_not_authorize_an_update(h):
    token = preview(h, DOC, note="documentacion/a.md", content="x")["token"]
    result = h.call("update_doc_note", note="documentacion/a.md", content="x", expected_sha256="0" * 64, token=token)
    assert result["ok"] is False
    assert ("PUT", "/docs/notes") not in h.runner.requests()


def test_doc_diff_changed_since_the_preview_is_refused(h):
    token = preview(h, DOC, note="documentacion/a.md", content="x")["token"]
    h.runner.responses[PREVIEW] = (200, {**DOC, "diff": "-someone else edited\n+x"})
    result = h.call("create_doc_note", note="documentacion/a.md", content="x", token=token)
    assert result["ok"] is False
    assert ("POST", "/docs/notes") not in h.runner.requests()
