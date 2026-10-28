"""Pre-check filter: runs BEFORE any Ansible process sees the plan.

`ansible-playbook --check` is not side-effect free on the controller (the runner,
which holds the keys): lookups and some keywords execute there during the
rehearsal, before the human sees anything. This filter rejects exactly those
constructs, plus forbidden targets. Everything else is allowed and left to the
human review of the rehearsal output.

It works on the parsed YAML (plain lists/dicts/strings), so it needs no Ansible.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

# Keywords that make work run on the controller or change how Ansible connects.
_FORBIDDEN_KEYS = {
    "local_action": "runs on the runner",
    "connection": "can switch to a local connection on the runner",
    "vars_prompt": "waits for terminal input",
    "strategy": "the runner fixes the execution strategy",
    "debugger": "opens an interactive debugger",
}
# Modules that act on the controller or change the inventory at runtime.
_FORBIDDEN_MODULES = {
    "add_host": "adds hosts at runtime, bypassing the target check",
    "fetch": "writes files on the runner",
    "slurp": "use the read catalog (read_file) to inspect files",
    "pause": "waits for terminal input",
    "include_vars": "put the vars in the playbook; a vars file could redefine the vars the runner sets",
    # Plan files are only scanned for lookups, so tasks loaded from them would skip every task rule.
    "include_tasks": "put the tasks in the playbook",
    "import_tasks": "put the tasks in the playbook",
    "include": "put the tasks in the playbook",
    "action": "write the module as the task key; action: hides it from these checks",
    "synchronize": "runs rsync on the runner; use copy or template",
}
# Lookups run on the controller: pipe/lines execute commands, file/env read the runner.
_LOOKUP = re.compile(r"\b(lookup|query|q)\s*\(", re.IGNORECASE)
# Inside Jinja, any mention of the lookup globals (aliasing, parenthesised calls) or of dunder
# attributes (template injection into Python objects: Ansible templating is not a sandbox).
_JINJA = re.compile(r"\{\{|\{%")
_JINJA_FORBIDDEN = re.compile(r"\b(lookup|query|q)\b|__", re.IGNORECASE)
# with_<name> loops ARE lookup plugins running on the runner (with_pipe, with_file, with_fileglob...).
# Only these pure ones are allowed.
_SAFE_WITH = {
    "with_items", "with_list", "with_dict", "with_indexed_items", "with_flattened", "with_together",
    "with_nested", "with_cartesian", "with_sequence", "with_subelements", "with_random_choice",
}  # fmt: skip
_LOCALHOST = re.compile(r"^(localhost|127(\.\d{1,3}){3}|::1)$")
# Keys whose value is a path read from the controller: must stay inside the bundle.
_PATH_KEYS = {
    "src", "file", "vars_files", "include_tasks", "import_tasks", "include_vars",
    "import_playbook", "include", "tasks_from", "vars_from", "defaults_from", "handlers_from", "dir",
}  # fmt: skip
_TASK_KEYWORDS = {
    "name", "when", "loop", "loop_control", "with_items", "with_dict", "with_list", "register", "notify",
    "become", "become_user", "become_method", "become_flags", "tags", "vars", "environment", "ignore_errors",
    "ignore_unreachable", "changed_when", "failed_when", "until", "retries", "delay", "no_log", "diff",
    "check_mode", "delegate_to", "delegate_facts", "run_once", "throttle", "timeout", "any_errors_fatal",
    "args", "block", "rescue", "always", "listen", "module_defaults", "collections", "async", "poll",
}  # fmt: skip
# Tasks whose effect check mode cannot predict: flagged in the dialog.
FLAGGED_MODULES = {"shell", "command", "raw", "script", "expect"}
# Tasks guarded by `when: not ansible_check_mode` never run in the rehearsal: flagged with this suffix.
SKIPPED_IN_CHECK = "skipped during the rehearsal (when: ansible_check_mode)"
# Vars the runner writes into the bundle inventory for the managed roles. Play, role and task vars
# beat inventory vars, so a plan redefining one could point ib_diag_source at a runner secret.
RUNNER_VARS = {"ib_management_address", "ib_diag_pubkey", "ib_ansible_pubkey", "ib_diag_source", "ib_kind", "ib_vmid"}
_RUNNER_VAR_DEFINITION = re.compile(rf"(?m)^[\s-]*[\"']?({'|'.join(sorted(RUNNER_VARS))})[\"']?\s*:")
SECRET_REF = re.compile(r"\bsecret_[a-z0-9_]+\b")
BUNDLE_FILE_DIRS = ("files/", "templates/")


@dataclass
class FilterResult:
    errors: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)
    hosts: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)
    secrets: set[str] = field(default_factory=set)

    @property
    def ok(self) -> bool:
        return not self.errors


def short_module(name: str) -> str:
    """'ansible.builtin.copy' -> 'copy'."""
    return name.rsplit(".", 1)[-1]


def _is_bundle_path(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return not (value.startswith(("/", "~", "\\")) or ".." in re.split(r"[/\\]", value) or "{{" in value)


def _role_error(name: Any) -> str | None:
    """Why `name` is not a role from the IaC repo, or None. Ansible also looks for roles in the playbook's own
    directory, so a role named after a plan directory (files, templates) would load the plan's files as tasks."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]+", name) or name + "/" in BUNDLE_FILE_DIRS:
        return f"role {name!r} must be a plain role name from the IaC repo."
    return None


def _strings(node: Any) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


class PlanFilter:
    def __init__(
        self,
        targets: set[str],
        groups: set[str],
        protected_vmids: Iterable[int] = (),
        protected_addresses: Iterable[str] = (),
    ):
        self._targets = targets
        self._groups = groups | {"all"}
        self._protected = [str(v) for v in protected_vmids]
        self._addresses = [a for a in protected_addresses if a]

    def check(self, plays: Any, files: dict[str, str] | None = None) -> FilterResult:
        result = FilterResult()
        if not isinstance(plays, list) or not plays or not all(isinstance(p, dict) for p in plays):
            result.errors.append("The playbook must be a non-empty YAML list of plays.")
            return result
        for index, play in enumerate(plays, 1):
            self._play(play, f"play {index}", result)
        self._scan_text(plays, "playbook", result)
        for path, content in (files or {}).items():
            # Only files/ and templates/: next to a playbook, Ansible auto-loads library/, *_plugins/,
            # collections/, group_vars/, host_vars/ and ansible.cfg, all of which act on the runner.
            if not _is_bundle_path(path) or not path.startswith(BUNDLE_FILE_DIRS) or path.endswith("/"):
                result.errors.append(f"File {path!r}: files must live under files/ or templates/ inside the plan.")
            # Templates are rendered on the runner: same lookup rule as the playbook.
            self._scan_text(content, f"file {path}", result)
            # A file loaded with vars_files/include_vars could redefine a runner var too.
            for name in sorted(set(_RUNNER_VAR_DEFINITION.findall(content))):
                result.errors.append(f"file {path}: '{name}' is set by the runner and cannot be redefined by a plan.")
        return result

    # --- structure -------------------------------------------------------------

    def _play(self, play: dict, where: str, result: FilterResult) -> None:
        if "import_playbook" in play:
            result.errors.append(f"{where}: import_playbook is not allowed; submit one playbook.")
            return
        hosts = play.get("hosts")
        patterns = hosts if isinstance(hosts, list) else str(hosts or "").replace(",", ":").split(":")
        patterns = [p.strip().lstrip("!&") for p in patterns if str(p).strip()]
        if not patterns:
            result.errors.append(f"{where}: 'hosts' is required.")
        for pattern in patterns:
            if _LOCALHOST.match(pattern):
                result.errors.append(f"{where}: {pattern} would run on the runner itself.")
            elif pattern not in self._targets and pattern not in self._groups:
                result.errors.append(f"{where}: unknown target or group {pattern!r}.")
            else:
                result.hosts.add(pattern)
        self._mapping(play, where, result)
        for section in ("pre_tasks", "tasks", "post_tasks", "handlers"):
            for i, task in enumerate(play.get(section) or [], 1):
                self._task(task, f"{where} {section}[{i}]", result)
        for role in play.get("roles") or []:
            error = _role_error(role.get("role", role.get("name")) if isinstance(role, dict) else role)
            if error:
                result.errors.append(f"{where}: {error}")

    def _mapping(self, node: Any, where: str, result: FilterResult) -> None:
        """Rules that apply at any depth: forbidden keywords, ansible_* overrides, controller paths."""
        if isinstance(node, list):
            for item in node:
                self._mapping(item, where, result)
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            key = str(key)
            if _JINJA.search(key):
                result.errors.append(f"{where}: templated keys are not allowed ({key[:60]!r}).")
            elif key.startswith("with_") and key not in _SAFE_WITH:
                result.errors.append(f"{where}: '{key}' is a lookup that runs on the runner; use loop: with a list.")
            elif key in _FORBIDDEN_KEYS:
                result.errors.append(f"{where}: '{key}' is not allowed ({_FORBIDDEN_KEYS[key]}).")
            elif key.strip() in RUNNER_VARS:
                result.errors.append(f"{where}: '{key}' is set by the runner and cannot be redefined by a plan.")
            elif key in ("register", "loop_var") and str(value) in RUNNER_VARS:
                result.errors.append(f"{where}: '{key}: {value}' would redefine a var set by the runner.")
            elif key.startswith("ansible_"):
                result.errors.append(f"{where}: '{key}' is not allowed; the runner sets connection variables.")
            elif key == "check_mode" and value is not True:
                result.errors.append(f"{where}: 'check_mode: {value}' would run for real during the rehearsal.")
            elif key == "delegate_to":
                self._delegate(value, where, result)
            elif key in _PATH_KEYS and not (key == "src" and node.get("remote_src") in (True, "yes", "true")):
                paths = value if isinstance(value, list) else [value]
                for path in paths:
                    if isinstance(path, dict):
                        continue  # e.g. include_tasks: {file: ...} is checked one level down
                    if not _is_bundle_path(path):
                        result.errors.append(f"{where}: {key}={path!r} must be a relative path inside the plan.")
            if key == "vars_files":
                result.errors.append(f"{where}: vars_files is not allowed; put the vars in the playbook.")
            self._mapping(value, where, result)

    def _delegate(self, value: Any, where: str, result: FilterResult) -> None:
        target = str(value).strip()
        if _LOCALHOST.match(target) or target not in self._targets:
            result.errors.append(f"{where}: delegate_to {target!r} must be a known target, never the runner.")
        else:
            result.hosts.add(target)

    def _task(self, task: Any, where: str, result: FilterResult) -> None:
        if not isinstance(task, dict):
            result.errors.append(f"{where}: a task must be a mapping.")
            return
        for section in ("block", "rescue", "always"):
            for i, inner in enumerate(task.get(section) or [], 1):
                self._task(inner, f"{where} {section}[{i}]", result)
        modules = [k for k in task if k not in _TASK_KEYWORDS and not str(k).startswith("with_")]
        if not modules and not any(s in task for s in ("block", "rescue", "always")):
            result.errors.append(f"{where}: no module found.")
        label = task.get("name") or where
        conditions = task.get("when")
        if any(re.search(r"\bnot\s+ansible_check_mode\b", str(c)) for c in (conditions if isinstance(conditions, list) else [conditions])):
            # Legitimate for steps that need an earlier install, but the dialog shows nothing for them.
            result.flagged.append(f"{label}: {SKIPPED_IN_CHECK}")
        for module in modules:
            short = short_module(str(module))
            result.modules.add(short)
            reason = _FORBIDDEN_MODULES.get(short)
            if reason:
                result.errors.append(f"{where}: module '{short}' is not allowed ({reason}).")
            args = task[module]
            if short in ("include_role", "import_role"):
                error = _role_error(args.get("name") if isinstance(args, dict) else args)
                if error:
                    result.errors.append(f"{where}: {error}")
            if short == "script":
                script = args if isinstance(args, str) else (args or {}).get("cmd") or (args or {}).get("free_form") or ""
                words = str(script).split()
                if not words or not _is_bundle_path(words[0]):
                    result.errors.append(f"{where}: script must be a relative path inside the plan.")
            elif isinstance(args, str) and "=" in args and short not in FLAGGED_MODULES | {"meta"}:
                # k=v strings hide controller paths (copy: src=/run/secrets/...) from the checks above.
                result.errors.append(f"{where}: write the arguments of '{short}' as a YAML mapping, not k=v.")
            if short in FLAGGED_MODULES:
                result.flagged.append(f"{label}: '{short}' cannot be predicted by check mode")
        refs = set(SECRET_REF.findall(" ".join(_strings({k: v for k, v in task.items() if k not in ("block", "rescue", "always")}))))
        if refs:
            result.secrets |= refs
            if task.get("no_log") is not True or task.get("diff") is not False:
                result.errors.append(
                    f"{where}: uses {', '.join(sorted(refs))}; set 'no_log: true' and 'diff: false' so the "
                    "secret never reaches the dialog or the model."
                )

    # --- free text ---------------------------------------------------------------

    def _scan_text(self, node: Any, where: str, result: FilterResult) -> None:
        for text in _strings(node):
            if _LOOKUP.search(text) or (_JINJA.search(text) and _JINJA_FORBIDDEN.search(text)):
                result.errors.append(
                    f"{where}: lookups and '__' attributes in templates run on the runner and are not allowed: {text[:80]!r}"
                )
            for address in self._addresses:
                if re.search(rf"(?<![\d.]){re.escape(address)}(?![\d.])", text):
                    result.errors.append(f"{where}: references the management address {address}.")
            for vmid in self._protected:
                if re.search(
                    rf"\b(qm|pct|vzdump|vmid[\"']?\s*[:=]\s*)\s*(\w+\s+)?{vmid}\b|/{vmid}\.conf\b|\b(vm|subvol|base)-{vmid}-",
                    text,
                ):
                    result.errors.append(f"{where}: references protected VMID {vmid}.")
        # Deduplicate while keeping order: one construct can appear in several strings.
        result.errors[:] = list(dict.fromkeys(result.errors))
