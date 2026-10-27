"""The preview token keeps the content; batches need one preview and one approval."""

from app.secrets_scan import secret_findings

PREVIEW = ("POST", "/docs/preview")
DOC = {"file": "documentacion/a.md", "needs_diff_confirmation": False, "diff": "--- /dev/null\n+++ b/x\n+x\n+y"}
GUIDE = {"file": "buenas-practicas/docker.md", "needs_diff_confirmation": True, "diff": "+pin tags"}


def _preview_answers(h, guideline_notes=()):
    def answer(method, path, body):
        if (method, path) == PREVIEW:
            payload = GUIDE if body["note"] in guideline_notes else DOC
            h.runner.responses[PREVIEW] = (200, {**payload, "file": body["note"]})

    h.runner.hook = answer


def test_create_needs_only_the_note_and_the_token(h):
    _preview_answers(h)
    token = h.call("preview_doc_note", note="documentacion/a.md", content="# A\nlong text")["token"]
    assert h.call("create_doc_note", note="documentacion/a.md", token=token)["ok"] is True
    (write,) = h.runner.bodies("POST", "/docs/notes")
    assert write["content"] == "# A\nlong text"


def test_update_takes_content_and_sha_from_the_token(h):
    _preview_answers(h)
    sha = "1" * 64
    token = h.call("preview_doc_note", note="documentacion/a.md", content="v2", expected_sha256=sha)["token"]
    assert h.call("update_doc_note", note="documentacion/a.md", token=token)["ok"] is True
    (write,) = h.runner.bodies("PUT", "/docs/notes")
    assert (write["content"], write["expected_sha256"]) == ("v2", sha)


def test_the_token_of_one_note_cannot_write_another(h):
    _preview_answers(h)
    token = h.call("preview_doc_note", note="documentacion/a.md", content="x")["token"]
    assert h.call("create_doc_note", note="documentacion/b.md", token=token)["ok"] is False
    assert ("POST", "/docs/notes") not in h.runner.requests()


def test_the_token_prefix_says_whether_the_write_needs_review(h):
    _preview_answers(h, guideline_notes={"buenas-practicas/docker.md"})
    assert h.call("preview_doc_note", note="documentacion/a.md", content="x")["token"].startswith("doc-clean-")
    assert h.call("preview_doc_note", note="buenas-practicas/docker.md", content="x")["token"].startswith("doc-review-")
    leaked = h.call("preview_doc_note", note="documentacion/a.md", content="db password: Sup3rS3cret!")
    assert leaked["token"].startswith("doc-review-") and leaked["secrets_suspected"] == ["assignment"]


def test_secret_references_are_not_secrets():
    assert secret_findings("password: {{ secret_vaultwarden_admin }}\nAPI_KEY=<en el .env>\ntoken: [REDACTED]") == []
    assert secret_findings("TS_AUTHKEY=tskey-auth-k1234567890abcdef") != []
    assert secret_findings("-----BEGIN OPENSSH PRIVATE KEY-----") == ["private key"]


def test_thirty_notes_are_one_preview_and_one_approval_in_one_runner_batch(h):
    _preview_answers(h)
    notes = [{"note": f"documentacion/cambios/n{i}.md", "content": f"# {i}\n" + "x\n" * 50} for i in range(30)]
    preview = h.call("preview_doc_batch", notes=notes, message="docs: reorganizar", diff_lines=1)
    assert preview["ok"] is True and preview["token"].startswith("batch-clean-")
    assert len(preview["notes"]) == 30 and preview["notes"][0]["action"] == "create"
    assert preview["notes"][0]["added"] == 2 and preview["notes"][0]["diff_truncated"] is True
    h.runner.responses[("POST", "/docs/batch")] = (200, {"notes": [], "commit": "abc"})
    result = h.call("apply_doc_batch", token=preview["token"])
    assert result["ok"] is True and result["commit"] == "abc"
    (batch,) = h.runner.bodies("POST", "/docs/batch")
    assert len(batch["items"]) == 30 and batch["confirmed"] is False and batch["message"] == "docs: reorganizar"
    assert batch["items"][3]["content"].startswith("# 3\n")
    assert h.call("apply_doc_batch", token=preview["token"])["ok"] is False  # single use


def test_a_batch_with_guidelines_is_reviewed_and_sent_confirmed(h):
    _preview_answers(h, guideline_notes={"buenas-practicas/docker.md"})
    notes = [{"note": "documentacion/a.md", "content": "a"}, {"note": "buenas-practicas/docker.md", "content": "b"}]
    preview = h.call("preview_doc_batch", notes=notes)
    assert preview["token"].startswith("batch-review-") and preview["guidelines"] is True
    h.call("apply_doc_batch", token=preview["token"])
    (batch,) = h.runner.bodies("POST", "/docs/batch")
    assert batch["confirmed"] is True


def test_a_batch_whose_notes_changed_since_the_preview_writes_nothing(h):
    _preview_answers(h)
    preview = h.call("preview_doc_batch", notes=[{"note": "documentacion/a.md", "content": "a"}])
    h.runner.hook = None
    h.runner.responses[PREVIEW] = (200, {**DOC, "file": "documentacion/a.md", "diff": "-edited meanwhile\n+a"})
    result = h.call("apply_doc_batch", token=preview["token"])
    assert result["ok"] is False and result["changed"] == ["documentacion/a.md"]
    assert ("POST", "/docs/batch") not in h.runner.requests()


def test_a_batch_with_a_refused_note_gets_no_token(h):
    def answer(method, path, body):
        if (method, path) == PREVIEW:
            h.runner.responses[PREVIEW] = (422, {"detail": "Invalid note path"}) if body["note"] == "x.md" else (200, DOC)

    h.runner.hook = answer
    result = h.call("preview_doc_batch", notes=[{"note": "documentacion/a.md", "content": "a"}, {"note": "x.md", "content": "b"}])
    assert result["ok"] is False and "token" not in result and result["errors"][0]["note"] == "x.md"


def test_a_single_note_token_is_not_a_batch_token(h):
    _preview_answers(h)
    token = h.call("preview_doc_note", note="documentacion/a.md", content="x")["token"]
    assert h.call("apply_doc_batch", token=token)["ok"] is False
    assert ("POST", "/docs/batch") not in h.runner.requests()
