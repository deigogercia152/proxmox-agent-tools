"""Plan reports show the output of the tasks marked ib_show_output and of debug tasks."""

import json

import yaml

from app.plans import report


def _raw(*tasks):
    return json.dumps(
        {
            "plays": [
                {"play": {"name": "p"}, "tasks": [{"task": {"name": name}, "hosts": {"media": result}} for name, result in tasks]}
            ],
            "stats": {"media": {"ok": len(tasks), "failures": 0, "unreachable": 0}},
        }
    )


COMMAND = {"action": "ansible.builtin.command", "changed": True, "stdout": "inet 10.0.0.21/24", "stderr": "warn"}


def _entry(parsed, name):
    return next(t for t in parsed["tasks"] if t["task"] == name)


def test_a_marked_task_shows_its_stdout_and_stderr():
    parsed = report.parse(_raw(("ip", COMMAND)), check=False, show={"ip"})
    assert _entry(parsed, "ip")["output"] == {"stdout": "inet 10.0.0.21/24", "stderr": "warn"}


def test_an_unmarked_successful_task_shows_no_output():
    parsed = report.parse(_raw(("ip", COMMAND)), check=False)
    assert "output" not in _entry(parsed, "ip")


def test_debug_tasks_always_show_their_message():
    debug = {"action": "ansible.builtin.debug", "msg": "uid=101000"}
    parsed = report.parse(_raw(("who", debug)), check=False)
    assert _entry(parsed, "who")["output"] == {"msg": "uid=101000"}


def test_output_is_truncated_and_redacted():
    long = {**COMMAND, "stdout": "password=hunter2-secret\n" + "x" * 5000, "stderr": ""}
    out = _entry(report.parse(_raw(("dump", long)), check=False, show={"dump"}), "dump")["output"]["stdout"]
    assert "hunter2" not in out
    assert len(out) < 2200 and "more characters" in out


def test_marks_are_read_from_task_vars_and_tags_also_inside_blocks():
    plays = yaml.safe_load(
        """
- hosts: media
  tasks:
    - name: by var
      ansible.builtin.command: id
      vars: {ib_show_output: true}
    - name: by tag
      ansible.builtin.command: id
      tags: [ib_show_output]
    - name: not marked
      ansible.builtin.command: id
    - block:
        - name: nested
          ansible.builtin.command: id
          vars: {ib_show_output: true}
"""
    )
    assert report.output_tasks(plays) == ["by var", "by tag", "nested"]
