"""Probe tasks: read-only commands that do run in the rehearsal.

A task marked `vars: {ib_probe: true}` (or tag ib_probe) that runs an allowlisted read-only
command with ansible.builtin.command gets `check_mode: false` from the runner, so its
output is real in the rehearsal and later tasks can use it (no more `| default('')`).
Plans still cannot write `check_mode: false` themselves: only these vetted tasks get it.
"""

from __future__ import annotations

import copy
import re
import shlex
from typing import Any, Callable

from ..catalog.ib_diag import CatalogError, check_meta_path, check_read_path

PROBE = "ib_probe"
_COMMAND = ("ansible.builtin.command", "command")
_TASK_LISTS = ("tasks", "pre_tasks", "post_tasks", "handlers", "block", "rescue", "always")
_WORD = re.compile(r"^[A-Za-z0-9_.:/@=,+%-]{1,256}$")
_JINJA = re.compile(r"\{\{|\{%")


def _any(*_: str) -> None:
    return None


def _paths(check: Callable[[str], str]) -> Callable[..., None]:
    def run(*args: str) -> None:
        paths = [a for a in args if not a.startswith("-")]
        if not paths:
            raise CatalogError("a path is required")
        for path in paths:
            check(path)

    return run


def _stat(*args: str) -> None:
    """stat [-L] [-c FORMAT] PATH...: the format is only %-codes and separators."""
    words = list(args)
    if "-c" in words:
        i = words.index("-c")
        if i + 1 >= len(words) or not re.fullmatch(r"[%A-Za-z:,./_-]{1,64}", words[i + 1]):
            raise CatalogError("stat -c needs a format of %-codes")
        del words[i : i + 2]
    if set(w for w in words if w.startswith("-")) - {"-L"}:
        raise CatalogError("stat takes only -L and -c FORMAT")
    _paths(check_meta_path)(*words)


_IFACE = re.compile(r"^[A-Za-z0-9_.@-]{1,15}$")


def _ip(*args: str) -> None:
    """ip [-4|-6|-br|-o] addr|route|link [show|list [dev IFACE]]: never add, del, flush, set or replace."""
    words = list(args)
    while words and words[0] in ("-4", "-6", "-br", "-o"):
        words.pop(0)
    if not words or words.pop(0) not in ("addr", "address", "a", "route", "r", "link", "l"):
        raise CatalogError("ip needs addr, route or link")
    if words and words[0] in ("show", "list", "ls"):
        words.pop(0)
    if words[:1] == ["dev"] and len(words) == 2 and _IFACE.match(words[1]):
        words = []
    if words:
        raise CatalogError("only `ip <object> show [dev IFACE]` reads")


def _units(*args: str) -> None:
    if not args or any(a.startswith("-") or not re.fullmatch(r"[A-Za-z0-9@._:-]{1,128}", a) for a in args):
        raise CatalogError("systemctl takes unit names only, no options")


def _getent(*args: str) -> None:
    if not args or args[0] not in ("passwd", "group", "hosts", "ahosts", "ahostsv4", "ahostsv6", "services"):
        raise CatalogError("getent reads passwd, group, hosts or services only (never shadow)")


def _vmid(*args: str) -> None:
    if len(args) != 1 or not args[0].isdigit():
        raise CatalogError("exactly one VMID")


# argv prefix -> check of the remaining words. Nothing here writes anything.
ALLOWED: dict[tuple[str, ...], Callable[..., None]] = {
    ("pct", "config"): _vmid,
    ("pct", "status"): _vmid,
    ("pct", "list"): _any,
    ("qm", "config"): _vmid,
    ("qm", "status"): _vmid,
    ("lxc-info",): _any,
    ("ip",): _ip,
    ("systemctl", "is-active"): _units,
    ("systemctl", "is-enabled"): _units,
    ("systemctl", "status"): _units,
    ("systemctl", "show"): _units,
    ("getent",): _getent,
    ("id",): _any,
    ("dpkg", "-l"): _any,
    ("apt-cache", "policy"): _any,
    ("findmnt",): _any,
    ("df",): _any,
    ("cat",): _paths(check_read_path),
    ("stat",): _stat,
    ("ls",): _paths(check_meta_path),
}


def _marked(task: dict) -> bool:
    tags = task.get("tags")
    tags = [tags] if isinstance(tags, str) else tags if isinstance(tags, list) else []
    variables = task.get("vars") if isinstance(task.get("vars"), dict) else {}
    return variables.get(PROBE) in (True, "true", "yes") or PROBE in tags


def _argv(task: dict) -> list[str]:
    module = next((m for m in _COMMAND if m in task), None)
    if module is None:
        raise CatalogError("only ansible.builtin.command can probe (never shell)")
    if "args" in task:
        raise CatalogError("no args (chdir, creates, stdin...)")
    changed = sorted(k for k in ("environment", "delegate_to", "become_user", "become_method") if k in task)
    if changed:
        raise CatalogError(f"a probe cannot set {', '.join(changed)}")
    value = task[module]
    if isinstance(value, dict):
        if set(value) - {"argv", "cmd"}:
            raise CatalogError("only argv or cmd")
        value = value.get("argv", value.get("cmd"))
    argv = [str(v) for v in value] if isinstance(value, list) else shlex.split(str(value or ""))
    if not argv:
        raise CatalogError("empty command")
    for word in argv:
        if _JINJA.search(word) or not _WORD.fullmatch(word):
            raise CatalogError(f"word {word!r} is not allowed (no templating, quotes or shell characters)")
    return argv


def _check(argv: list[str]) -> None:
    for prefix, check in sorted(ALLOWED.items(), key=lambda item: -len(item[0])):
        if tuple(argv[: len(prefix)]) == prefix:
            check(*argv[len(prefix) :])
            return
    raise CatalogError(f"{' '.join(argv[:2])} is not a read-only command the rehearsal may run")


def mark(plays: Any) -> tuple[Any, list[str], list[str]]:
    """(plays with check_mode: false on valid probes, their names, errors). The input is not modified."""
    plays = copy.deepcopy(plays)
    names: list[str] = []
    errors: list[str] = []

    def walk(items: Any) -> None:
        for task in items if isinstance(items, list) else []:
            if not isinstance(task, dict):
                continue
            for key in _TASK_LISTS:
                walk(task.get(key))
            if not _marked(task):
                continue
            label = task.get("name") or "unnamed task"
            try:
                _check(_argv(task))
            except CatalogError as exc:
                errors.append(f"Probe task {label!r}: {exc}.")
                continue
            task["check_mode"] = False
            task["changed_when"] = False
            names.append(str(label))

    walk(plays)
    return plays, names, errors
