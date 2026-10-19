"""The dialog and the confirmation must show what the rehearsal did not run."""

from app.plans import report

PLAN = {
    "id": "abc123",
    "hash": "f" * 64,
    "title": "Deploy Vaultwarden",
    "tier": "service",
    "phase": "",
    "targets": ["media"],
    "flagged": ["start: skipped during the rehearsal (when: ansible_check_mode)"],
    "check": {"ok": True, "tasks": [{"host": "media", "task": "start", "module": "service", "status": "skipped"}]},
}


def test_dialog_lists_tasks_skipped_during_the_rehearsal():
    text = report.dialog(PLAN)
    assert "Skipped during the rehearsal" in text
    assert "- start: skipped during the rehearsal (when: ansible_check_mode)" in text


def test_confirmation_counts_tasks_skipped_during_the_rehearsal():
    assert "skipped in rehearsal: 1" in report.confirm(PLAN)


def test_plans_without_skipped_tasks_show_no_skip_section():
    plan = {**PLAN, "flagged": ["restart: 'command' cannot be predicted by check mode"]}
    assert "Skipped during the rehearsal" not in report.dialog(plan)
    assert "skipped in rehearsal" not in report.confirm(plan)
