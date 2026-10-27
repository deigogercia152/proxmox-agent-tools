"""preview_move_notes / move_notes and preview_archive_notes / archive_notes."""

MOVE_PREVIEW = ("POST", "/docs/moves/preview")
PREVIEW = {
    "moves": [{"src": "documentacion/a.md", "dst": "documentacion/b.md", "sha256": "1" * 64}],
    "rewrites": [{"note": "documentacion/c.md", "written_as": "documentacion/c.md", "links": 2, "sha256": "2" * 64}],
    "folders": ["documentacion"],
    "needs_diff_confirmation": False,
}


def test_a_move_is_one_preview_and_one_approved_call(h):
    h.runner.responses[MOVE_PREVIEW] = (200, PREVIEW)
    preview = h.call("preview_move_notes", moves=[{"src": "documentacion/a.md", "dst": "documentacion/b.md"}], message="docs: rename")
    assert preview["ok"] is True and preview["links_rewritten"] == [{"note": "documentacion/c.md", "links": 2}]
    h.runner.responses[("POST", "/docs/moves")] = (200, {"commit": "abc"})
    assert h.call("move_notes", token=preview["token"])["ok"] is True
    (body,) = h.runner.bodies("POST", "/docs/moves")
    assert body["moves"] == [{"src": "documentacion/a.md", "dst": "documentacion/b.md"}]
    assert body["message"] == "docs: rename" and body["confirmed"] is False
    assert h.call("move_notes", token=preview["token"])["ok"] is False


def test_archive_sends_the_destinations_the_runner_resolved(h):
    h.runner.responses[MOVE_PREVIEW] = (200, {**PREVIEW, "moves": [{"src": "documentacion/a.md", "dst": "documentacion/archivo/2026-10-27/documentacion/a.md", "sha256": "1" * 64}]})
    preview = h.call("preview_archive_notes", notes=["documentacion/a.md"])
    assert h.runner.bodies(*MOVE_PREVIEW)[0] == {"archive": ["documentacion/a.md"]}
    h.call("archive_notes", token=preview["token"])
    assert h.runner.bodies(*MOVE_PREVIEW)[1] == {"moves": [{"src": "documentacion/a.md", "dst": "documentacion/archivo/2026-10-27/documentacion/a.md"}]}
    (body,) = h.runner.bodies("POST", "/docs/moves")
    assert body["moves"][0]["dst"].startswith("documentacion/archivo/")


def test_a_move_whose_notes_changed_since_the_preview_moves_nothing(h):
    h.runner.responses[MOVE_PREVIEW] = (200, PREVIEW)
    token = h.call("preview_move_notes", moves=[{"src": "documentacion/a.md", "dst": "documentacion/b.md"}])["token"]
    h.runner.responses[MOVE_PREVIEW] = (200, {**PREVIEW, "rewrites": [{**PREVIEW["rewrites"][0], "sha256": "3" * 64}]})
    assert h.call("move_notes", token=token)["ok"] is False
    assert ("POST", "/docs/moves") not in h.runner.requests()


def test_a_move_token_cannot_archive(h):
    h.runner.responses[MOVE_PREVIEW] = (200, PREVIEW)
    token = h.call("preview_move_notes", moves=[{"src": "documentacion/a.md", "dst": "documentacion/b.md"}])["token"]
    assert h.call("archive_notes", token=token)["ok"] is False


def test_moves_that_touch_guidelines_are_sent_confirmed_without_a_grant(h):
    h.runner.responses[MOVE_PREVIEW] = (200, {**PREVIEW, "folders": ["buenas-practicas"], "needs_diff_confirmation": True})
    token = h.call("preview_move_notes", moves=[{"src": "buenas-practicas/a.md", "dst": "buenas-practicas/b.md"}])["token"]
    h.call("move_notes", token=token)
    (body,) = h.runner.bodies("POST", "/docs/moves")
    assert body["confirmed"] is True and ("POST", "/docs/grants") not in h.runner.requests()
