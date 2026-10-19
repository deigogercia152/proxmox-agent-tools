"""The dialog and the confirmation must show what the rehearsal did not run."""

import re

from app.plans import report
from app.plans.filter import SKIPPED_IN_CHECK

SKIPPED = [f"start: {SKIPPED_IN_CHECK}", f"enable: {SKIPPED_IN_CHECK}"]
PLAN = {
    "id": "abc123",
    "hash": "f" * 64,
    "title": "Deploy Vaultwarden",
    "tier": "service",
    "phase": "",
    "targets": ["media"],
    "flagged": SKIPPED,
    "check": {"ok": True, "tasks": [{"host": "media", "task": "start", "module": "service", "status": "skipped"}]},
}


def test_dialog_lists_every_task_skipped_during_the_rehearsal():
    text = report.dialog(PLAN)
    assert all(entry in text for entry in SKIPPED)


def test_confirmation_counts_the_tasks_skipped_during_the_rehearsal():
    assert re.search(r"(?i)skipped[^\n·]*\b2\b", report.confirm(PLAN))


def test_plans_without_skipped_tasks_mention_no_skipped_tasks():
    plan = {**PLAN, "flagged": ["restart: 'command' cannot be predicted by check mode"]}
    assert "skipped" not in report.dialog(plan).lower()
    assert "skipped" not in report.confirm(plan).lower()
