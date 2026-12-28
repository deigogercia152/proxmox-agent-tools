"""propose_plan(patch=...) over the previous plan, and the documentation note modes."""

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.docs.writer import NoteWriter
from app.inventory.targets import Inventory, parse_inventory
from app.main import create_app
from app.plans.patch import PatchError, apply_patch
from app.plans.service import PlanService

from test_plan_apply_control import INVENTORY, ScriptedAnsible

KEY = "w" * 40
AUTH = {"Authorization": f"Bearer {KEY}"}

PLAYBOOK = """- hosts: media
  tasks:
    - name: one
      ansible.builtin.copy: {content: "1", dest: /etc/one}
    - name: two
      ansible.builtin.template: {src: files/two.j2, dest: /etc/two}
"""
PATCH = """--- a/playbook.yml
+++ b/playbook.yml
@@ -3,2 +3,2 @@
     - name: one
-      ansible.builtin.copy: {content: "1", dest: /etc/one}
+      ansible.builtin.copy: {content: "uno", dest: /etc/one}
"""


@pytest.fixture
def env(tmp_path):
    vault = tmp_path / "vault"
    (vault / "documentacion").mkdir(parents=True)
    ansible = ScriptedAnsible()
    plans = PlanService(
        data_dir=tmp_path / "runner",
        inventory=lambda: Inventory(parse_inventory(INVENTORY), (), ()),
        runner=ansible,
        secrets=type("S", (), {"ensure": lambda self, refs: ("", [])})(),
        notes=NoteWriter(vault),
        background=False,
    )
    return TestClient(create_app(Settings(api_key=KEY, vault_dir=vault), plans=plans)), ansible, vault, tmp_path / "runner" / "plans"


def _propose(client, **body):
    return client.post("/plans", json={"title": "Change files", **body}, headers=AUTH)


def _apply(client, plan):
    return client.post(f"/plans/{plan['id']}/approve", json={"hash": plan["hash"]}, headers=AUTH).json()


# --- patch ----------------------------------------------------------------------------------------


def test_a_patch_revises_the_previous_playbook_and_keeps_its_files(env):
    client, _, _, plans_dir = env
    first = _propose(client, playbook=PLAYBOOK, files={"files/two.j2": "dos"}).json()
    second = _propose(client, patch=PATCH, revises=first["id"]).json()
    assert second["status"] == "checked" and second["id"] != first["id"]
    bundle = plans_dir / second["id"] / "bundle"
    assert 'content: "uno"' in (bundle / "playbook.yml").read_text() and "name: two" in (bundle / "playbook.yml").read_text()
    assert (bundle / "files" / "two.j2").read_text() == "dos"
    assert client.get(f"/plans/{first['id']}", headers=AUTH).json()["status"] == "superseded"


def test_a_patch_that_does_not_match_is_refused_with_advice(env):
    client, _, _, _ = env
    first = _propose(client, playbook=PLAYBOOK, files={"files/two.j2": "dos"}).json()
    bad = PATCH.replace('content: "1"', 'content: "7"')
    response = _propose(client, patch=bad, revises=first["id"])
    assert response.status_code == 422 and "whole playbook" in str(response.json())


@pytest.mark.parametrize("body", [{"patch": PATCH}, {"patch": PATCH, "revises": "f" * 16}, {"patch": PATCH, "playbook": PLAYBOOK, "revises": "f" * 16}, {}])
def test_a_patch_needs_an_existing_previous_plan_and_no_playbook(env, body):
    client, _, _, _ = env
    assert _propose(client, **body).status_code in (404, 422)


def test_apply_patch_is_strict_and_finds_moved_hunks():
    text = "a\nb\nc\nd\n"
    assert apply_patch(text, "@@ -2,1 +2,1 @@\n-b\n+B\n") == "a\nB\nc\nd\n"
    assert apply_patch("x\n" + text, "@@ -2,1 +2,1 @@\n-b\n+B\n") == "x\na\nB\nc\nd\n"  # offset by one line
    with pytest.raises(PatchError):
        apply_patch(text, "@@ -2,1 +2,1 @@\n-zz\n+B\n")
    with pytest.raises(PatchError):
        apply_patch(text, "no hunks here")


# --- documentation modes --------------------------------------------------------------------------


def test_append_section_adds_to_the_note_as_it_is_at_apply_time(env):
    client, _, vault, _ = env
    sheet = vault / "documentacion" / "1001.md"
    sheet.write_text("# 1001\n\n## Historial\n- 2026-10-26: creado\n")
    plan = _propose(client, playbook=PLAYBOOK, files={"files/two.j2": "x"}, doc_note="documentacion/1001.md",
                    doc_content="- 2026-10-27: DNS fijo", doc_mode="append_section").json()  # fmt: skip
    assert "+- 2026-10-27: DNS fijo" in plan["doc"]["diff"]
    sheet.write_text(sheet.read_text() + "- 2026-10-27: editado por el usuario\n")  # edited before apply
    done = _apply(client, plan)
    assert done["status"] == "applied" and done["doc_result"]["updated"] is True
    assert sheet.read_text().endswith("- 2026-10-27: editado por el usuario\n\n- 2026-10-27: DNS fijo\n")


def test_create_and_update_modes_insist(env):
    client, _, vault, _ = env
    (vault / "documentacion" / "existe.md").write_text("x")
    common = {"playbook": PLAYBOOK, "files": {"files/two.j2": "x"}, "doc_content": "y"}
    assert _propose(client, doc_note="documentacion/existe.md", doc_mode="create", **common).status_code == 422
    assert _propose(client, doc_note="documentacion/nueva.md", doc_mode="update", **common).status_code == 422
    assert _propose(client, doc_note="documentacion/nueva.md", doc_mode="bogus", **common).status_code == 422


def test_doc_on_failure_records_a_failed_plan(env):
    client, ansible, vault, _ = env
    ansible.apply = "timeout"
    plan = _propose(client, playbook=PLAYBOOK, files={"files/two.j2": "x"}, doc_note="documentacion/cambios/intento.md",
                    doc_content="# Intento fallido", doc_on_failure=True).json()  # fmt: skip
    done = _apply(client, plan)
    assert done["status"] == "failed" and done["doc_result"]["created"] is True
    assert (vault / "documentacion/cambios/intento.md").read_text() == "# Intento fallido"


def test_without_doc_on_failure_a_failed_plan_writes_no_note(env):
    client, ansible, vault, _ = env
    ansible.apply = "timeout"
    plan = _propose(client, playbook=PLAYBOOK, files={"files/two.j2": "x"}, doc_note="documentacion/cambios/x.md", doc_content="x").json()
    assert _apply(client, plan)["status"] == "failed"
    assert not (vault / "documentacion/cambios/x.md").exists()


def test_plans_without_the_new_options_keep_their_hash(env, tmp_path):
    client, _, _, plans_dir = env
    plan = _propose(client, playbook=PLAYBOOK, files={"files/two.j2": "x"}, doc_note="documentacion/a.md", doc_content="a").json()
    meta = (plans_dir / plan["id"] / "bundle" / "plan.json").read_text()
    assert '"mode"' not in meta and '"on_failure"' not in meta
