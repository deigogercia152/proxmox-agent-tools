"""Plan lifecycle: propose -> filter -> bundle -> rehearse -> (human) approve -> apply.

States: checked -> applying -> applied | failed | cancelled, or checked -> rejected |
superseded | cancelled. Only a `checked` plan can be approved, only with its exact hash,
only while it is recent and only after the bundle on disk still hashes to it. Apply runs
in the background, at most one plan per target at a time (a host plan locks every
target), and stops at the first failure: continuing or undoing needs a new plan. A run
that times out or is cancelled is killed with its ssh children and frees its targets.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Protocol

from ..core.keys import KeyUnavailable, public_key as _public_key
from ..docs.writer import NoteError, NoteWriter
from ..inventory.targets import Inventory, Target
from . import bundle, report
from .ansible_cli import CANCELLED, TIMED_OUT, PlaybookRunner
from .filter import PlanFilter
from . import probe
from .patch import PatchError, apply_patch
from .secrets import SecretError, SecretStore


class PlanRejected(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class PlanNotFound(LookupError):
    pass


class PlanConflict(RuntimeError):
    pass


class Hooks(Protocol):
    """Snapshots before apply and health checks after it (see app.plans.safety)."""

    def plan_snapshots(self, targets: list[Target]) -> tuple[list[str], list[str]]: ...
    def snapshot(self, plan_id: str, targets: list[Target]) -> list[dict[str, Any]]: ...
    def rollback(self, taken: list[dict[str, Any]]) -> list[dict[str, Any]]: ...
    def health(self, checks: list[dict[str, Any]]) -> list[dict[str, Any]]: ...


class NoHooks:
    def plan_snapshots(self, targets):
        return [], []

    def snapshot(self, plan_id, targets):
        return []

    def rollback(self, taken):
        return []

    def health(self, checks):
        return []


@dataclass
class PlanInput:
    title: str
    playbook: str
    files: dict[str, str] = field(default_factory=dict)
    doc_note: str | None = None
    doc_content: str | None = None
    phase: str | None = None
    revises: str | None = None
    health_checks: list[dict[str, Any]] = field(default_factory=list)
    # auto: create, or replace the version seen at the rehearsal; create/update: insist on one;
    # append_section: add doc_content at the end of the note as it is at apply time.
    doc_mode: str = "auto"
    # Write the documentation note even when the apply fails, times out or is cancelled.
    doc_on_failure: bool = False
    # Unified diff over the playbook of plan `revises`, instead of the whole playbook.
    patch: str | None = None


DOC_MODES = ("auto", "create", "update", "append_section")
# Written by the runner into every bundle; everything else in it came from the plan's files.
_RUNNER_ENTRIES = {"playbook.yml", "playbook.src.yml", "ansible.cfg", "inventory.yml", "secrets.yml", "plan.json", "roles", bundle.MANAGED_DIR}


# A firewall reload on the target Ansible is connected to can drop that very SSH session.
_FIREWALL = re.compile(r"\b(nftables|nft|iptables|ip6tables|ufw|firewalld)\b", re.IGNORECASE)
FIREWALL_WARNING = (
    "This plan touches the firewall (nftables/iptables) of a target it connects to over SSH: "
    "allow established connections and the runner's SSH before loading the rules, or the run can "
    "lose its connection (it then ends failed by timeout)."
)
_BUSY = ("applying", "rolling_back")


def _yaml(text: str) -> Any:
    import yaml

    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PlanRejected([f"The playbook is not valid YAML: {exc}"]) from exc


def _appended(current: str, section: str) -> str:
    return current.rstrip("\n") + "\n\n" + section.strip("\n") + "\n"


class PlanService:
    def __init__(
        self,
        *,
        data_dir: Path,
        inventory: Callable[[], Inventory],
        runner: PlaybookRunner,
        secrets: SecretStore,
        notes: NoteWriter,
        docs_folder: str = "documentacion",
        roles_dir: Path | None = None,
        managed_roles_dir: Path | None = None,
        ssh_dir: Path = Path("/run/secrets"),
        protected_vmids: tuple[int, ...] = (),
        protected_addresses: tuple[str, ...] = (),
        allow_pct_remote: bool = False,
        write_user: str = "ansible",
        known_hosts: tuple[Path, ...] = (),
        hooks: Hooks | None = None,
        recorder: Callable[[str, Path, dict], str | None] | None = None,
        parse_yaml: Callable[[str], Any] = _yaml,
        background: bool = True,
        public_key: Callable[[Path], str] = _public_key,
        max_age_hours: float = 24,
        clock: Callable[[], float] = time.time,
    ):
        self._dir = data_dir / "plans"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._inventory = inventory
        self._runner = runner
        self._secrets = secrets
        self._notes = notes
        self._docs_folder = docs_folder
        self._roles = roles_dir
        # ansible/roles shipped with the runner; with it, every host also gets the runner vars.
        self._managed = managed_roles_dir
        self._public_key = public_key
        self._ssh = ssh_dir
        self._protected_vmids = protected_vmids
        self._protected_addresses = protected_addresses
        self._allow_pct = allow_pct_remote
        self._write_user = write_user
        self._known_hosts = known_hosts  # iac/known_hosts, written by enrollment
        self._hooks = hooks or NoHooks()
        self._record = recorder
        self._parse = parse_yaml
        self._background = background
        self._max_age = max_age_hours * 3600
        self._clock = clock
        self._lock = threading.Lock()
        self._cancels: dict[str, threading.Event] = {}
        self._mark_interrupted()

    # --- state ---------------------------------------------------------------------

    def _state_path(self, plan_id: str) -> Path:
        if not plan_id.isalnum() or len(plan_id) != 16:
            raise PlanNotFound(f"Plan not found: {plan_id}")
        return self._dir / plan_id / "state.json"

    def _load(self, plan_id: str) -> dict[str, Any]:
        path = self._state_path(plan_id)
        if not path.is_file():
            raise PlanNotFound(f"Plan not found: {plan_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def _save(self, state: dict[str, Any]) -> None:
        path = self._state_path(state["id"])
        temp = path.with_name(f".state.{uuid.uuid4().hex}.tmp")
        temp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        os.replace(temp, path)

    def _mark_interrupted(self) -> None:
        for path in self._dir.glob("*/state.json"):
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("status") in ("applying", "rolling_back"):
                state.update(status="interrupted", error="The runner restarted during apply; check the targets.")
                self._save(state)

    def _stale(self, state: dict[str, Any]) -> bool:
        return self._max_age > 0 and self._clock() - state.get("created_at", 0) > self._max_age

    def view(self, state: dict[str, Any]) -> dict[str, Any]:
        state = {**state}
        if state.get("status") == "checked" and self._stale(state):
            state["stale"] = True
        return {**state, "dialog": report.dialog(state), "confirm": report.confirm(state)}

    def _states(self) -> list[dict[str, Any]]:
        states = []
        for path in self._dir.glob("*/state.json"):
            try:
                states.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return states

    def active(self) -> list[dict[str, Any]]:
        """Plans holding a lock right now, with the targets they lock."""
        keep = ("id", "title", "status", "tier", "targets", "approved_at")
        return [{k: s.get(k) for k in keep} for s in self._states() if s.get("status") in _BUSY]

    @staticmethod
    def _conflicts(state: dict[str, Any], other: dict[str, Any]) -> bool:
        if "host" in (state.get("tier"), other.get("tier")):
            return True  # the host runs every guest: a host plan locks them all
        return bool(set(state.get("targets") or []) & set(other.get("targets") or []))

    def get(self, plan_id: str) -> dict[str, Any]:
        return self.view(self._load(plan_id))

    # --- propose --------------------------------------------------------------------

    def _allowed(self, inv: Inventory) -> list[Target]:
        # LXCs with their own SSH are ordinary SSH targets; only the pct_remote path waits for the CVE fix.
        return [t for t in inv.all() if not inv.is_protected(t) and (t.connection != "pct" or self._allow_pct)]

    @staticmethod
    def _resolve(patterns: set[str], targets: list[Target]) -> list[Target]:
        names = {t.name for t in targets}
        chosen = {t.name for t in targets if "all" in patterns or t.name in patterns or set(t.groups) & patterns}
        return [t for t in targets if t.name in chosen and t.name in names]

    def _patched(self, plan: PlanInput) -> PlanInput:
        """The full plan a `patch` describes: the previous playbook patched, and its files unless new ones are given."""
        if plan.playbook.strip():
            raise PlanRejected(["Give either playbook or patch, not both."])
        if not plan.revises:
            raise PlanRejected(["A patch applies to the plan named in revises; set revises=<previous plan id>."])
        try:
            root = self._state_path(plan.revises).parent / "bundle"
        except PlanNotFound as exc:
            raise PlanRejected([str(exc)]) from exc
        # The playbook as the model wrote it: with probes, playbook.yml is the runner's rewrite.
        source = root / "playbook.src.yml" if (root / "playbook.src.yml").is_file() else root / "playbook.yml"
        if not source.is_file():
            raise PlanRejected([f"Plan {plan.revises} has no playbook to patch; send the whole playbook."])
        try:
            playbook = apply_patch(source.read_text(encoding="utf-8"), plan.patch or "")
        except PatchError as exc:
            raise PlanRejected([str(exc)]) from exc
        files = plan.files
        if not files:
            files = {
                p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
                for p in sorted(root.rglob("*"))
                if p.is_file() and p.relative_to(root).parts[0] not in _RUNNER_ENTRIES
            }
        return replace(plan, playbook=playbook, files=files, patch=None)

    def _doc_preview(self, plan: PlanInput) -> dict[str, Any] | None:
        if not plan.doc_note:
            return None
        if plan.doc_mode not in DOC_MODES:
            raise PlanRejected([f"doc_mode must be one of: {', '.join(DOC_MODES)}."])
        try:
            if self._notes.folder_of(plan.doc_note) != self._docs_folder:
                raise PlanRejected([f"The plan's documentation note must be under {self._docs_folder}/."])
            current = self._notes.current(plan.doc_note)
            if plan.doc_mode == "create" and current is not None:
                raise PlanRejected([f"doc_mode create: {plan.doc_note} already exists; use update or append_section."])
            if plan.doc_mode == "update" and current is None:
                raise PlanRejected([f"doc_mode update: {plan.doc_note} does not exist; use create."])
            content = plan.doc_content or ""
            if plan.doc_mode == "append_section" and current is not None:
                content = _appended(current.decode("utf-8", errors="replace"), content)
            preview = self._notes.preview(plan.doc_note, content)
        except NoteError as exc:
            raise PlanRejected([str(exc)]) from exc
        doc = {"file": preview["file"], "diff": preview["diff"], "base_sha256": preview["current_sha256"]}
        if plan.doc_mode != "auto":
            doc["mode"] = plan.doc_mode
        if plan.doc_on_failure:
            doc["on_failure"] = True
        return doc

    def _write_doc(self, plan_id: str, state: dict[str, Any], doc: dict[str, Any]) -> None:
        author = f"plan {plan_id}"
        try:
            if doc.get("mode") == "append_section":
                current = self._notes.current(doc["note"])
                if current is None:
                    state["doc_result"] = self._notes.create(doc["note"], doc["content"], author=author)
                else:
                    text = _appended(current.decode("utf-8", errors="replace"), doc["content"])
                    sha = hashlib.sha256(current).hexdigest()
                    state["doc_result"] = self._notes.update(doc["note"], text, sha, author=author)
            elif state["doc"]["base_sha256"]:
                state["doc_result"] = self._notes.update(doc["note"], doc["content"], state["doc"]["base_sha256"], author=author)
            else:
                state["doc_result"] = self._notes.create(doc["note"], doc["content"], author=author)
        except NoteError as exc:
            state["doc_result"] = {"error": str(exc)}

    def propose(self, plan: PlanInput) -> dict[str, Any]:
        if plan.patch:
            plan = self._patched(plan)
        elif not plan.playbook.strip():
            raise PlanRejected(["The plan needs a playbook (or a patch with revises)."])
        plays = self._parse(plan.playbook)
        inv = self._inventory()
        allowed = self._allowed(inv)
        groups = {g for t in allowed for g in t.groups}
        checked = PlanFilter(
            {t.name for t in allowed}, groups, self._protected_vmids, self._protected_addresses
        ).check(plays, plan.files)
        if not checked.ok:
            disabled = {t.name for t in inv.all() if t.connection == "pct" and not inv.is_protected(t)} - {t.name for t in allowed}
            raise PlanRejected(
                [
                    f"{e} LXC targets reached through the host are disabled until ALLOW_PCT_REMOTE=true "
                    "(CVE-2026-16658); enroll the container over its own SSH (enroll_guest with an address) instead."
                    if any(f"'{name}'" in e for name in disabled)
                    else e
                    for e in checked.errors
                ]
            )

        marked, probes, probe_errors = probe.mark(plays)
        if probe_errors:
            raise PlanRejected(probe_errors)
        playbook_text, files = plan.playbook, dict(plan.files)
        if probes:
            import yaml

            # The runner, not the plan, adds check_mode: false to the vetted probes; the original stays beside it.
            playbook_text = yaml.safe_dump(marked, sort_keys=False, allow_unicode=True)
            files["playbook.src.yml"] = plan.playbook

        targets = self._resolve(checked.hosts, allowed)
        if not targets:
            raise PlanRejected(["The plan does not reach any allowed target."])
        tier = "host" if any(t.kind == "host" for t in targets) else "service"
        if tier == "host" and not (plan.phase and "/" in plan.phase):
            raise PlanRejected(["Plans that change the Proxmox host must be phased: set phase like '1/3'."])

        doc = self._doc_preview(plan)

        try:
            secrets_text, created = self._secrets.ensure(checked.secrets)
        except SecretError as exc:
            raise PlanRejected([str(exc)]) from exc

        snapshots, no_snapshot = self._hooks.plan_snapshots(targets)
        meta = {
            "title": plan.title,
            "phase": plan.phase,
            "targets": [t.name for t in targets],
            "doc": {
                "note": plan.doc_note,
                "content": plan.doc_content,
                **({"mode": plan.doc_mode} if plan.doc_mode != "auto" else {}),
                **({"on_failure": True} if plan.doc_on_failure else {}),
            }
            if plan.doc_note
            else None,
            "health_checks": plan.health_checks,
        }
        extra = None
        if self._managed is not None:
            try:
                extra = bundle.runner_vars(self._protected_addresses, self._ssh, self._public_key)
            except KeyUnavailable as exc:
                raise PlanRejected([f"The runner could not read its own public key: {exc}"]) from exc
        staging = self._dir / f".staging-{uuid.uuid4().hex}"
        try:
            digest = bundle.build(
                staging / "bundle",
                playbook=playbook_text,
                files=files,
                roles_dir=self._roles,
                inventory_text=bundle.render_inventory(targets, inv, self._ssh, self._write_user, extra, self._known_hosts),
                secrets_text=secrets_text,
                meta=meta,
                managed_roles_dir=self._managed,
            )
        except bundle.BundleError as exc:
            raise PlanRejected([str(exc)]) from exc
        plan_id = digest[:16]
        final = self._dir / plan_id
        with self._lock:
            if final.exists():
                bundle.remove(staging / "bundle")
                staging.rmdir()
                state = self._load(plan_id)
                if state["status"] not in ("rejected", "superseded"):
                    return self.view(state)
            else:
                staging.rename(final)

        show = report.output_tasks(plays)
        code, raw = self._runner.run(final / "bundle", check=True)
        state = {
            "id": plan_id,
            "hash": digest,
            "title": plan.title,
            "phase": plan.phase,
            "tier": tier,
            "targets": [t.name for t in targets],
            "flagged": checked.flagged,
            "secrets_created": created,
            "snapshots": snapshots,
            "no_snapshot": no_snapshot,
            "doc": doc,
            "check": report.parse(raw, check=True, show=set(show), probes=set(probes)),
            "show_output": show,
            "probes": probes,
            "check_exit_code": code,
            "status": "checked",
            "warnings": [FIREWALL_WARNING] if _FIREWALL.search(plan.playbook + "\n".join(plan.files.values())) else [],
            "revises": plan.revises,
            "created_at": self._clock(),
        }
        with self._lock:
            self._save(state)
            if plan.revises and plan.revises != plan_id:
                try:
                    old = self._load(plan.revises)
                    if old["status"] == "checked":
                        old.update(status="superseded", superseded_by=plan_id)
                        self._save(old)
                except PlanNotFound:
                    pass
        return self.view(state)

    # --- decide -----------------------------------------------------------------------

    def reject(self, plan_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._load(plan_id)
            if state["status"] != "checked":
                raise PlanConflict(f"Plan {plan_id} is {state['status']}, not waiting for approval.")
            state["status"] = "rejected"
            self._save(state)
        return self.view(state)

    def approve(self, plan_id: str, approved_hash: str) -> dict[str, Any]:
        with self._lock:
            state = self._load(plan_id)
            if state["status"] == "superseded":
                raise PlanConflict(
                    f"Plan {plan_id} was replaced by plan {state.get('superseded_by')} (superseded). Nothing was "
                    "applied: apply the new plan, or propose this one again."
                )
            if state["status"] != "checked":
                raise PlanConflict(f"Plan {plan_id} is {state['status']}; only a rehearsed plan can be approved.")
            if approved_hash != state["hash"]:
                raise PlanConflict("The approved hash does not match this plan. Nothing was applied.")
            if self._stale(state):
                hours = (self._clock() - state.get("created_at", 0)) / 3600
                raise PlanConflict(
                    f"Plan {plan_id} was rehearsed {hours:.0f} h ago: the system may have changed since then. "
                    "Nothing was applied: propose it again (revises=<this id>) and show the new rehearsal."
                )
            if bundle.digest(self._dir / plan_id / "bundle") != state["hash"]:
                raise PlanConflict("The plan bundle changed on disk after the rehearsal. Nothing was applied.")
            self._ensure_free(state)
            self._cancels[plan_id] = threading.Event()
            state.update(status="applying", approved_at=time.time())
            self._save(state)
        if self._background:
            threading.Thread(target=self._apply, args=(plan_id,), daemon=True).start()
        else:
            self._apply(plan_id)
        return self.get(plan_id)

    def _ensure_free(self, state: dict[str, Any]) -> None:
        """Refuse while another plan applies or rolls back on the same targets. Call it holding the lock."""
        busy = [s for s in self._states() if s.get("status") in _BUSY and s.get("id") != state["id"] and self._conflicts(state, s)]
        if busy:
            other = busy[0]
            raise PlanConflict(
                f"Plan {other['id']} is still {other['status']} on {', '.join(other.get('targets') or [])}; wait "
                f"for it to finish or cancel it with cancel_plan."
            )

    def cancel(self, plan_id: str) -> dict[str, Any]:
        """Stop a plan: a running apply is killed (with its ssh children); a rehearsed one can no longer be applied."""
        with self._lock:
            state = self._load(plan_id)
            if state["status"] == "checked":
                state.update(status="cancelled", finished_at=time.time())
                self._save(state)
                return self.view(state)
            if state["status"] != "applying":
                raise PlanConflict(f"Plan {plan_id} is {state['status']}; only a rehearsed or applying plan can be cancelled.")
            event = self._cancels.get(plan_id)
            if event is None:
                # No run of this process owns it (it should have been marked interrupted): free the lock.
                state.update(status="cancelled", error="Cancelled; no running apply was found.", finished_at=time.time())
                self._save(state)
                return self.view(state)
            event.set()
            state["cancel_requested_at"] = time.time()
            self._save(state)
        return self.view(state)

    # --- rollback ------------------------------------------------------------------------

    _ROLLBACKABLE = ("applied", "applied_unhealthy", "failed")

    def rollback_preview(self, plan_id: str) -> dict[str, Any]:
        state = self._load(plan_id)
        taken = state.get("snapshots_taken") or []
        if state["status"] not in self._ROLLBACKABLE or not taken:
            raise PlanConflict(f"Plan {plan_id} ({state['status']}) has nothing to roll back.")
        lines = [f"**Roll back plan {plan_id}: {state['title']}**", "Every change made since these snapshots is lost:"]
        for entry in taken:
            if "snapshot" in entry:
                lines.append(f"- {entry['target']} (VMID {entry['vmid']}) -> snapshot `{entry['snapshot']}`")
            else:
                lines.append(f"- {entry['target']}: host, NOT rolled back (config backup in {entry.get('backup_dir')})")
        return {"id": plan_id, "hash": state["hash"], "snapshots": taken, "dialog": "\n".join(lines)}

    def rollback(self, plan_id: str, approved_hash: str) -> dict[str, Any]:
        with self._lock:
            state = self._load(plan_id)
            if approved_hash != state["hash"]:
                raise PlanConflict("The approved hash does not match this plan. Nothing was rolled back.")
            if state["status"] not in self._ROLLBACKABLE or not state.get("snapshots_taken"):
                raise PlanConflict(f"Plan {plan_id} ({state['status']}) has nothing to roll back.")
            self._ensure_free(state)
            state["status"] = "rolling_back"
            self._save(state)
        try:
            state["rollback"] = self._hooks.rollback(state["snapshots_taken"])
            state["status"] = "rolled_back" if all(r.get("ok") or "snapshot" not in r for r in state["rollback"]) else "rollback_failed"
        except Exception as exc:
            state.update(status="rollback_failed", error=f"{type(exc).__name__}: {exc}")
        self._save(state)
        return self.view(state)

    def _apply(self, plan_id: str) -> None:
        cancel = self._cancels.setdefault(plan_id, threading.Event())
        state = self._load(plan_id)
        root = self._dir / plan_id / "bundle"
        meta = json.loads((root / "plan.json").read_text(encoding="utf-8"))
        try:
            # Checked again right before use: the approval is for these exact bytes.
            if bundle.digest(root) != state["hash"]:
                raise PlanConflict("The plan bundle changed after approval. Nothing was applied.")
            inv = self._inventory()
            targets = [t for t in self._allowed(inv) if t.name in state["targets"]]
            state["snapshots_taken"] = self._hooks.snapshot(plan_id, targets)
            self._save(state)
            if cancel.is_set():
                state.update(status="cancelled", error="Cancelled before Ansible started; nothing was applied.")
                return

            code, raw = self._runner.run(root, check=False, cancel=cancel)
            state["apply"] = report.parse(raw, check=False, show=set(state.get("show_output") or []))
            state["apply_exit_code"] = code
            if code == CANCELLED:
                state.update(status="cancelled", error="Cancelled: the run was killed mid-way. Check the targets.")
                return
            if code == TIMED_OUT or report.timed_out(state["apply"]):
                state.update(
                    status="failed",
                    failure="timeout",
                    error="The run timed out and was killed; its targets are free again. Check the targets "
                    "(a firewall reload dropping the SSH session is the usual cause).",
                )
                return
            if code != 0 or not state["apply"]["ok"]:
                state.update(status="failed", error="A task failed; the run stopped there. Continuing or undoing needs a new plan.")
                return

            state["health"] = self._hooks.health(meta.get("health_checks") or [])
            unhealthy = [h for h in state["health"] if not h.get("ok")]

            doc = meta.get("doc")
            if doc:
                self._write_doc(plan_id, state, doc)

            if self._record:
                state["recorded"] = self._record(plan_id, root, state)
            state["status"] = "applied" if not unhealthy else "applied_unhealthy"
        except Exception as exc:  # never leave a plan stuck in "applying"
            state.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            doc = meta.get("doc")
            if doc and doc.get("on_failure") and state.get("status") in ("failed", "cancelled") and "doc_result" not in state:
                self._write_doc(plan_id, state, doc)  # record what happened even though the plan did not finish
            self._cancels.pop(plan_id, None)
            state["finished_at"] = time.time()
            self._save(state)


def git_recorder(iac_dir: Path) -> Callable[[str, Path, dict], str | None]:
    """Record each applied plan in the IaC git repo: iac/plans/<date>-<id>/."""
    import subprocess

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-c", "user.name=infra-brain-runner", "-c", "user.email=runner@infra-brain.local", *args],
            cwd=iac_dir,
            capture_output=True,
            timeout=60,
            check=False,
        )

    def record(plan_id: str, root: Path, state: dict) -> str | None:
        if not (iac_dir / ".git").exists():
            git("init", "-q")
        dest = iac_dir / "plans" / f"{time.strftime('%Y%m%d-%H%M%S')}-{plan_id}"
        dest.mkdir(parents=True)
        for name in ("playbook.yml", "plan.json"):
            shutil.copy(root / name, dest / name)
        for sub in ("files", "templates"):
            if (root / sub).is_dir():
                shutil.copytree(root / sub, dest / sub)
        for path in [dest, *dest.rglob("*")]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        git("add", "--", str(dest.relative_to(iac_dir)))
        if (iac_dir / "secrets").is_dir():
            git("add", "--", "secrets")  # encrypted only; the vault password never enters the repo
        done = git("commit", "-q", "-m", f"plan({plan_id}): {state['title']}")
        return str(dest.relative_to(iac_dir)) if done.returncode == 0 else None

    return record
