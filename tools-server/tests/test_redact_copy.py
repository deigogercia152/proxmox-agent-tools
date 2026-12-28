"""redact.py is copied in runner and tools-server (separate images): both copies must stay identical."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_redact_matches_the_runner_copy():
    runner = ROOT / "runner" / "app" / "catalog" / "redact.py"
    if not runner.is_file():
        pytest.skip("runner sources not next to tools-server (e.g. inside the image)")
    ours = ROOT / "tools-server" / "app" / "core" / "redact.py"
    assert ours.read_text(encoding="utf-8") == runner.read_text(encoding="utf-8"), (
        "Change both copies of redact.py together."
    )
