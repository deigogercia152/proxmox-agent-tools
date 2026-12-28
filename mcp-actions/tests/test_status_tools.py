"""runner_status, vault_sync_status and vault_sync_now pass the runner's answer."""

STATUS = {
    "version": "2.0.0",
    "active_plans": [{"id": "a" * 16, "targets": ["guest-nw"], "status": "applying"}],
    "locked_targets": ["guest-nw"],
    "vault_sync": {"conflicts": ["documentacion/x (conflicted copy).md"], "last_run": {"ok": True}},
}


def test_runner_status_shows_plans_and_locks(h):
    h.runner.responses[("GET", "/status")] = (200, STATUS)
    result = h.call("runner_status")
    assert result["ok"] is True and result["locked_targets"] == ["guest-nw"]


def test_vault_sync_status_is_only_the_sync_part(h):
    h.runner.responses[("GET", "/status")] = (200, STATUS)
    result = h.call("vault_sync_status")
    assert result == {"ok": True, **STATUS["vault_sync"]}


def test_vault_sync_now_posts_to_the_runner_and_passes_a_refusal(h):
    h.runner.responses[("POST", "/vault/sync")] = (503, {"detail": "VAULT_SYNC_TRIGGER is not set"})
    result = h.call("vault_sync_now")
    assert ("POST", "/vault/sync") in h.runner.requests() and result["ok"] is False and result["status"] == 503
