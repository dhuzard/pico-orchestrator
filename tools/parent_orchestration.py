#!/usr/bin/env python3
"""Durable parent-run lifecycle for Pi orchestration.

Start happens before routing. Every terminal path finalizes the same run;
GitHub adapter records remain child references. This module persists only
closed metadata, never prompts, issue bodies, environment values, or stderr.
"""
from __future__ import annotations

import argparse
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import provenance
import github_integration
import routing_engine as engine
import run_lease
import session_scope

STATUSES = {"COMPLETED", "BLOCKED", "FAILED", "PARTIAL"}
# "abandoned" is written only by `_reconcile_open` when a run ends without a COMPLETED outcome;
# it is never accepted from an event.
PHASE_STATUSES = {"not_started", "in_progress", "completed", "blocked", "failed", "partial"}
WORKER_STATUSES = {"not_started", "in_progress", "completed", "blocked", "failed"}
RECONCILED_STATUS = "abandoned"
# Bounds on `worker_overrides` (the schema carries the same global limit).
MAX_WORKER_OVERRIDES = 200
MAX_OVERRIDES_PER_WORKER = 8
ROUTES = {"CODEX", "CLAUDE", "CLAUDE_CODEX", "CODEX_CLAUDE_CODEX"}
ESCALATION_TARGETS = {
    "CODEX": {"CLAUDE_CODEX", "CODEX_CLAUDE_CODEX"},
    "CLAUDE": {"CLAUDE_CODEX", "CODEX_CLAUDE_CODEX"},
    "CLAUDE_CODEX": {"CODEX_CLAUDE_CODEX"},
    "CODEX_CLAUDE_CODEX": set(),
}
CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,99}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
VERSION_RE = re.compile(r"^(?:>=)?[0-9]+\.[0-9]+\.[0-9]+$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
REFERENCE_RE = re.compile(r"^checkpoints/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[0-9]{4}\.json$")
REASONING_EFFORTS = {"low", "medium", "high"}
# Why a phase was re-routed to a stronger route/capacity. Escalation is never
# implicit: the parent records one of these when it re-classifies a phase.
ESCALATION_REASONS = {"FAILED_ATTEMPTS", "REVIEW_FINDINGS", "AMBIGUITY", "ARCHITECTURE",
                      "SECURITY_SENSITIVE", "SEMANTIC_RISK", "CONTEXT_BUDGET"}
# Written only by a `diff_floors` event: the worker's real diff hit `.pi/routing.yaml` path floors that require a
# stronger route or capacity than the one that ran (CLASSIFICATION_UNDERRATED_BY_DIFF).
PATH_FLOOR_REASON = "PATH_FLOOR"
DIFF_FLOOR_STATUSES = {"passed", "underrated"}
MAX_DIFF_FLOOR_CHECKS = 20
# Both the built-in policy and project routing may each define up to 64 rules.
MAX_PATH_FLOOR_RULES = 128
# Floored paths kept on a PATH_FLOOR escalation: the re-route that confirms it must cover them.
MAX_ESCALATION_PATHS = 200
# Route changes (escalations of any reason) one phase may record. Past it the phase cannot be re-routed: the event is
# refused with PARENT_ESCALATION_LIMIT, nothing changes, and the run stays IN_PROGRESS (resumable, finishable PARTIAL).
MAX_ESCALATIONS_PER_PHASE = 8
COMPACTION_REASONS = {"budget", "threshold", "overflow", "manual"}
USAGE_BACKENDS = {"claude-code", "pi-subagent", "antigravity-cli"}
USAGE_COUNTERS = ("duration_ms", "input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "total_tokens")
# A wave groups routed tasks with disjoint write scopes that run concurrently;
# it is integrated into the parent checkout only after all its workers return.
WAVE_STATUSES = ("declared", "integrating", "integrated", "abandoned")
# An integration can also be abandoned after the lifecycle verifies restoration of the parent checkout.
WAVE_EVENT_STATUSES = WAVE_STATUSES
WAVE_OPEN_STATUSES = {"declared", "integrating"}
ACTIVITY_EXCERPT_CHARS = 300
ACTIVITY_SUMMARY_CHARS = 600
ACTIVITY_GOAL_CHARS = 200
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
LOCK_WAIT_SECONDS = 5
# Resume checkpoint (audit A10): the parent checkout's path, branch and HEAD at
# the last phase boundary or worker approval, compared with the live checkout
# before a resumed run may continue.
CHECKPOINT_EVENT_REASONS = {"worker_approval"}
OWNER_RE = run_lease.OWNER_RE
CHECKPOINT_FIELDS = ("worktree", "branch", "head")
MAX_RESUME_CHECKS = 50
POLICY_PATH = ROOT / "routing" / "default-policy.yaml"
TASK_TYPES = frozenset(json.loads((ROOT / "schemas" / "task.schema.json").read_text())["properties"]["task_type"]["enum"])


class ParentRunError(Exception):
    def __init__(self, detail: str, *, error_code: str = "PARENT_EVENT_INVALID", details: dict | None = None):
        self.error_code = error_code
        # Closed, non-secret metadata (lease holder, expected/actual checkpoint) for the caller.
        self.details = details
        super().__init__(detail)


class ParentRunBlocked(ParentRunError):
    def __init__(self, code: str):
        self.code = _safe(code, CODE_RE, "blocker code")
        super().__init__(self.code)


@contextmanager
def _run_lock(repo_root: Path, run_id: str):
    """Serialize read-modify-write operations for one parent across processes.

    The lock file is shared with provenance.add_step/update_step/
    update_orchestration_metrics, so parent events and step records of
    concurrent wave workers never overwrite one another.
    """
    try:
        with provenance.run_lock(repo_root, run_id, wait_seconds=LOCK_WAIT_SECONDS):
            yield
    except provenance.RunLockTimeout as exc:
        raise ParentRunError("parent record is busy", error_code="PARENT_LOCK_TIMEOUT") from exc


def _recorded_owner(repo_root: Path, run_id: str) -> str | None:
    record = provenance.get_run(repo_root, run_id)
    parent = record.get("parent_orchestration")
    return parent.get("owner_id") if isinstance(parent, dict) else None


@contextmanager
def _owned(run_id: str, owner_id: str | None, repo_root: Path):
    """Every write to a parent run: the lease lock (outer), the owner check, then the run lock.

    The caller must hold the run's lease, or the lease must be free and the
    caller be the run's recorded owner (run_lease.guard). Lock order is always
    lease, then run: takeover and resume take them in the same order.
    """
    try:
        with run_lease.guard(run_id, owner_id, recorded_owner=lambda: _recorded_owner(repo_root, run_id),
                             repo_root=repo_root) as held:
            with _run_lock(repo_root, run_id):
                yield held
    except run_lease.LeaseError as exc:
        raise _lease_failure(exc) from exc


def required_review_steps(route: str, *, policy_path: Path = POLICY_PATH) -> set[str]:
    """Independent-review step ids of a route's fixed topology, across all intents."""
    try:
        execution = engine.load_yaml(policy_path).get("execution") or {}
    except (OSError, AttributeError, ValueError, engine.yaml.YAMLError) as exc:
        raise ParentRunError("routing policy is unavailable", error_code="PARENT_POLICY_UNAVAILABLE") from exc
    intents = execution.get(route, {}).get("primary_intents") or {}
    return {step["id"] for plan in intents.values() for step in plan.get("steps") or []
            if step.get("independent_review") is True}


def _missing_reviews(phases: list[dict], profile: str | None = None) -> list[str]:
    """Routed phases whose mandatory independent review never completed."""
    missing = []
    for phase in phases:
        # Blocked or failed attempts may remain in a repaired run; they claim no result.
        if phase["route"] is None or phase["status"] in {"blocked", "failed"}:
            continue
        epoch = len(phase.get("escalations") or [])
        completed = {worker["step_id"] for worker in phase["workers"]
                     if worker["status"] == "completed" and worker.get("route_epoch", 0) == epoch}
        effective_route = (phase.get("escalations") or [{}])[-1].get("to_route") or phase["route"]
        required = required_review_steps(effective_route)
        if profile == "trio":
            # A lead-authored status cannot stand in for observed execution.
            required.update(engine.TRIO_REVIEWERS.values())
            required.add("codex_worker")
            required.update(step["id"] for step in engine.CANONICAL_ROUTE_TOPOLOGY[effective_route]
                            if step["role"] == "specifier")
            completed &= {worker["step_id"] for worker in phase["workers"]
                          if worker.get("auto_recorded") and worker.get("route_epoch", 0) == epoch}
        missing += [f"{phase['id']}:{step}" for step in sorted(required - completed)]
    return missing


def _safe(value: str | None, pattern: re.Pattern, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not pattern.fullmatch(value) or provenance._contains_secret_like_content(value):
        raise ParentRunError(f"invalid {field}")
    return value


def _retry_activity(parent: dict, phase: dict, step_id: str) -> tuple[bool, bool]:
    """(started, succeeded): after the step's last recorded failure, has it been started again on its current
    route, and did that start return without error? A start without a route never counts, and a start that has
    not returned (or returned an error) is not a success."""
    route = (phase.get("escalations") or [{}])[-1].get("to_route") or phase["route"]
    last_failed = -1
    start = -1
    succeeded = False
    for index, entry in enumerate(parent.get("activity") or []):
        if entry.get("task_id") != phase["id"] or entry.get("step_id") != step_id:
            continue
        if entry["status"] == "failed":
            last_failed, start, succeeded = index, -1, False
        elif entry["status"] == "started" and entry.get("route") == route and last_failed >= 0:
            start, succeeded = index, False
        elif entry["status"] == "finished" and start > last_failed >= 0:
            succeeded = True
    return start > last_failed >= 0, succeeded


SECRET_MASK = "[withheld]"
# Credential shapes masked in recorded excerpts, on top of provenance's content patterns. Conservative: the
# whole matching span is replaced, never the surrounding text.
_EXCERPT_SECRET_PATTERNS = (
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"glpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
    # An assignment masks only a secret-like value (16+ characters, no spaces): "token: 80 passes" is prose.
    re.compile(r"(?i)\b(?:password|passwd|pwd|token|secret|api[_-]?key|apikey)\b\s*[:=]\s*[A-Za-z0-9_\-./+=]{16,}"),
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@\S*"),
    re.compile(r"\bnpm_[A-Za-z0-9]{20,}"),
    re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,}"),
)


def _mask_secrets(text: str) -> str:
    for pattern in (*provenance._SECRET_CONTENT_PATTERNS, *_EXCERPT_SECRET_PATTERNS):
        text = pattern.sub(SECRET_MASK, text)
    return text


def _bounded_text(value: str, limit: int) -> str:
    """Single-line, control-free text of at most `limit` characters. Secret-like spans are masked in the whole
    (bounded to 8x) text first and the cut comes last, so a token that straddles the cut is masked, not split;
    a long unbroken run left at the cut is dropped as a possible partial token."""
    text = " ".join(CONTROL_RE.sub(" ", ANSI_RE.sub("", value[:limit * 8])).split())
    text = _mask_secrets(text)
    if provenance._contains_secret_like_content(text):
        return "[withheld: secret-like content]"
    if len(text) > limit:
        cut = text[:limit]
        if not text[limit].isspace():
            tail = re.search(r"\S{16,}$", cut)
            if tail:
                cut = cut[:tail.start()]
        text = cut
    return text.strip()


def _parent(record: dict) -> dict:
    parent = record.get("parent_orchestration")
    if not isinstance(parent, dict):
        raise ParentRunError("run is not a parent orchestration run")
    return parent


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def capture_checkout(worktree: Path) -> dict:
    """Live path, branch (null when detached) and HEAD (null without commits) of a checkout."""
    def git(*args: str) -> str | None:
        try:
            result = subprocess.run(["git", "-C", str(worktree), *args], shell=False,
                                    capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return (result.stdout.strip() or None) if result.returncode == 0 else None
    return {"worktree": str(Path(worktree).resolve()), "branch": git("symbolic-ref", "--quiet", "--short", "HEAD"),
            "head": git("rev-parse", "--verify", "--quiet", "HEAD")}


def _checkpoint(parent: dict, *, reason: str, phase: str | None = None, worktree: Path | None = None) -> None:
    """Persist the checkout at a boundary. A record without a known worktree (legacy) is left alone."""
    previous = parent.get("checkpoint")
    if worktree is None:
        if not isinstance(previous, dict) or not previous.get("worktree"):
            return
        worktree = Path(previous["worktree"])
    live = capture_checkout(worktree)
    phase = phase or (previous or {}).get("phase") or "start"
    if isinstance(previous, dict):
        if (previous.get("phase") == phase and previous.get("reason") == reason
                and all(previous.get(field) == live[field] for field in CHECKPOINT_FIELDS)):
            return  # nothing moved: a repeated event leaves the record byte-identical
        sequence = previous.get("sequence", 0) + 1
    else:
        sequence = 1
    parent["checkpoint"] = {**live, "phase": phase, "reason": reason, "recorded_at": _now(), "sequence": sequence}


def _direct_delivery(worktree: Path, head: str | None, requested: str) -> dict:
    """A direct objective covers its own local changes. Policy can narrow that scope.

    Choose a delivery ceiling before routing, including offline. This never grants
    a GitHub write. Delivery still checks the live default branch before every write.
    """
    import autonomy_policy
    import workspace_authorization

    scope = {"requested_mode": requested, "mode": "local", "state": "awaiting", "repairs": 0}
    try:
        path = autonomy_policy.policy_path(worktree)
        local = autonomy_policy.read_policy(path)
        committed, _ = workspace_authorization.committed_policy(path.parent.parent, head) if head else (None, None)
    except (autonomy_policy.AutonomyPolicyError, OSError, subprocess.TimeoutExpired):
        return {**scope, "local_blocker": "AUTONOMY_POLICY_INVALID"}

    # Neither deleting a committed restriction nor editing it in the checkout
    # can turn a denial into the no-policy default.
    for policy in (committed, local):
        if policy is not None and (policy["profile"] == "manual" or
                                   not all(policy["permissions"][key] for key in workspace_authorization.REQUIRED)):
            return {**scope, "local_blocker": "MUTATION_AUTHORIZATION_REQUIRED"}
    if requested == "local" or not committed or local != committed:
        return scope
    permissions = committed["permissions"]
    if permissions["push_branch"] and permissions["create_pr"]:
        merge = requested == "merge" and permissions["mark_pr_ready"] and permissions["merge"]["enabled"]
        scope["mode"] = "merge" if merge else "draft"
    return scope


def start(*, worktree: Path, explicit_repo: str | None = None, repo_root: Path = ROOT,
          owner_id: str | None = None, pid: int | None = None, delivery: str | None = None) -> dict:
    """Create the parent run; with `owner_id`, the caller is its recorded owner and takes its lease.

    Without an owner the run is unowned (in-process use and tests): it accepts
    writes from any caller, exactly like a record created before leases.
    """
    parent = {"target_repository": None, "policy_version": None, "phases": [],
              "mutations": {"github": 0, "code": 0}, "final_status": "IN_PROGRESS", "blocker_code": None,
              "context": empty_context(), "owner_id": _safe(owner_id, OWNER_RE, "owner id")}
    if delivery is not None and (delivery not in ("merge", "draft", "local") or owner_id is None):
        raise ParentRunError("delivery needs a command scope and an owned run")
    if engine.execution_profile() == "trio":
        parent["execution_profile"] = "trio"
    record = provenance.start_run(repo_root, backlog_id=None, github_issue=None,
                                  user_objective="Parent orchestration run",
                                  route_task_result=None, starting_commit=None,
                                  parent_orchestration=parent)
    lease = None
    try:
        parent["target_repository"] = github_integration.resolve_target(worktree, explicit_repo)
        if parent.get("execution_profile") == "trio":
            import autonomy_policy
            try:
                parent["repair_limit"] = autonomy_policy.limits(worktree)["repair_attempts"]
            except autonomy_policy.AutonomyPolicyError:
                # A malformed policy cannot authorize extra work. Keep read-only diagnostics available.
                parent["repair_limit"] = 0
        _checkpoint(parent, reason="run_start", phase="start", worktree=worktree)
        if delivery is not None:
            parent["delivery"] = _direct_delivery(worktree, parent["checkpoint"]["head"], delivery)
        provenance.update_parent_orchestration(repo_root, record["run_id"], parent)
        if owner_id is not None:
            lease = run_lease.acquire(record["run_id"], owner_id, pid=pid, repo_root=repo_root)["lease"]
    except github_integration.IntegrationError as exc:
        # The record already exists even when target resolution fails.
        finish(record["run_id"], "BLOCKED", blocker_code=exc.code, owner_id=owner_id, repo_root=repo_root)
    except run_lease.LeaseError as exc:
        finish(record["run_id"], "BLOCKED", blocker_code=exc.code, owner_id=owner_id, repo_root=repo_root)
    except Exception:
        # Keep the trace terminal even when Git discovery itself fails.
        finish(record["run_id"], "FAILED", blocker_code="TARGET_RESOLUTION_FAILED", owner_id=owner_id,
               repo_root=repo_root)
    current = provenance.get_run(repo_root, record["run_id"])["parent_orchestration"]
    result = {"run_id": record["run_id"], "target_repository": current["target_repository"],
              "status": current["final_status"], "blocker_code": current["blocker_code"]}
    if "delivery" in current:
        result["delivery"] = current["delivery"]
    if lease is not None and current["final_status"] == "IN_PROGRESS":
        result["lease"] = lease
    return result


def _lease_failure(exc: run_lease.LeaseError) -> ParentRunError:
    return ParentRunError(exc.detail, error_code=exc.code,
                          details={"lease": exc.lease, "lease_state": exc.state, "stale_reason": exc.stale_reason,
                                   "holder_alive": exc.holder_alive})


def _verify_checkpoint_unlocked(run_id: str, worktree: Path, owner_id: str, repo_root: Path) -> dict:
    """Compare the recorded checkpoint with the live checkout and record the check.

    Caller holds the lease lock and the run lock. A verified check makes the
    caller the run's recorded owner. A difference, or a missing checkpoint (a
    record from before checkpoints existed), is recorded and returned; the run
    stays IN_PROGRESS for an operator to decide. Nothing is ever re-based.
    """
    record = provenance.get_run(repo_root, run_id)
    parent = _parent(record)
    expected = parent.get("checkpoint")
    live = capture_checkout(worktree)
    if not isinstance(expected, dict):
        check = {"at": _now(), "owner_id": owner_id, "previous_owner_id": parent.get("owner_id"),
                 "status": "unverified", "reason_code": "RESUME_CHECKPOINT_MISSING", "mismatches": []}
    else:
        mismatches = [{"field": field, "expected": expected.get(field), "actual": live[field]}
                      for field in CHECKPOINT_FIELDS if expected.get(field) != live[field]]
        check = {"at": _now(), "owner_id": owner_id, "previous_owner_id": parent.get("owner_id"),
                 "status": "drift" if mismatches else "verified",
                 "reason_code": "RESUME_CHECKPOINT_DRIFT" if mismatches else None, "mismatches": mismatches}
    parent.setdefault("resume_checks", []).append(check)
    parent["resume_checks"] = parent["resume_checks"][-MAX_RESUME_CHECKS:]
    if check["status"] == "verified":
        # A verified resume makes the caller the owner; `previous_owner_id` keeps who owned it before.
        parent["owner_id"] = owner_id
    provenance.update_parent_orchestration(repo_root, run_id, parent)
    return {"check": check, "checkpoint": expected, "live": live}


def resume(run_id: str, *, worktree: Path, owner_id: str, pid: int | None = None,
           explicit_repo: str | None = None, handoff: bool = False, caller_pid: int | None = None,
           repo_root: Path = ROOT) -> dict:
    """Continue an IN_PROGRESS run in a new process: verify identity, take the lease, verify the checkpoint.

    A terminal run returns its status without a lease. A live lease of another
    owner fails closed (RUN_LEASE_HELD), a stale one too (RUN_LEASE_STALE,
    recoverable only by `run_lease.py takeover`). The run state is re-read
    under the run lock after the lease is taken. Checkpoint drift
    (RESUME_CHECKPOINT_DRIFT) or a missing checkpoint (RESUME_CHECKPOINT_MISSING)
    refuses the resume with the expected and actual values, records the check,
    releases the lease just taken and leaves the run IN_PROGRESS.
    """
    current = status(run_id, repo_root=repo_root, worktree=worktree, explicit_repo=explicit_repo)
    if current["status"] != "IN_PROGRESS":
        return current
    try:
        with run_lease.claim(run_id, owner_id, pid=pid, handoff=handoff, caller_pid=caller_pid,
                             repo_root=repo_root) as held:
            with _run_lock(repo_root, run_id):
                if provenance.get_run(repo_root, run_id)["outcome"] != "in_progress":
                    held.release()  # finished between the status read and the lease
                    return status(run_id, repo_root=repo_root)
                verdict = _verify_checkpoint_unlocked(run_id, worktree, owner_id, repo_root)
                mid_integration = _mid_integration(_parent(provenance.get_run(repo_root, run_id)))
            if verdict["check"]["status"] != "verified" or mid_integration:
                held.release()
            lease = held.lease
    except run_lease.LeaseError as exc:
        raise _lease_failure(exc) from exc
    check = verdict["check"]
    if check["status"] != "verified":
        detail = ("run has no resume checkpoint and cannot be verified" if check["status"] == "unverified"
                  else "checkout differs from the resume checkpoint: " +
                  ", ".join(f"{item['field']} expected {item['expected']} actual {item['actual']}"
                            for item in check["mismatches"]))
        raise ParentRunError(detail, error_code=check["reason_code"],
                             details={"expected": verdict["checkpoint"], "actual": verdict["live"],
                                      "mismatches": check["mismatches"], "run_status": "IN_PROGRESS"})
    if mid_integration:
        # HEAD may be unchanged while the tree holds a half-applied merge, so the checkpoint cannot prove it clean.
        raise ParentRunError(
            "a wave was mid-integration when the run stopped; the checkout may hold a half-applied merge. "
            "Cancel the execution (`pico exec cancel`, which abandons the open wave) and start a new run",
            error_code="RESUME_MID_INTEGRATION", details={"run_status": "IN_PROGRESS"})
    return {**current, "lease": lease, "checkpoint": verdict["checkpoint"]}


def status(run_id: str, *, repo_root: Path = ROOT, worktree: Path | None = None,
           explicit_repo: str | None = None) -> dict:
    """Verify that the parent record is readable from orchestrator-owned storage."""
    record = provenance.get_run(repo_root, run_id)
    parent = _parent(record)
    if worktree is not None and parent["final_status"] == "IN_PROGRESS":
        if parent.get("execution_profile") != engine.execution_profile():
            raise ParentRunError("resume with the original PICO_PROFILE", error_code="EXECUTION_PROFILE_MISMATCH")
        try:
            target = github_integration.resolve_target(worktree, explicit_repo)
        except github_integration.IntegrationError as exc:
            raise ParentRunError("target repository cannot be verified", error_code=exc.code) from exc
        if target != parent["target_repository"]:
            raise ParentRunError("target repository changed", error_code="SESSION_REPOSITORY_MISMATCH")
    return {"run_id": run_id, "target_repository": parent["target_repository"],
            "status": parent["final_status"], "blocker_code": parent["blocker_code"],
            **({"delivery": parent["delivery"]} if "delivery" in parent else {}),
            "reroute_phases": sorted(phase["id"] for phase in parent["phases"]
                                     if phase.get("route") is not None and phase.get("status") == "in_progress"),
            # Tasks a mutating worker may have written for and that no integrated wave covers yet: a resumed lifecycle
            # refuses to integrate them until their worktrees are bound (and so diff-checked) again.
            "bound_phases": sorted(phase["id"] for phase in parent["phases"] if phase.get("workspace_bound")),
            # A latched parent-checkout scope check: a resumed lifecycle keeps refusing workers and COMPLETED.
            "scope_latch": scope_latch(parent),
            "path_floor_phases": sorted(phase["id"] for phase in parent["phases"]
                                        if any(e.get("reason") == PATH_FLOOR_REASON for e in phase.get("escalations") or [])
                                        and phase.get("workspace_bound"))}


def empty_context() -> dict:
    return {"starting_commit": None, "baseline_tokens": None, "peak_context_tokens": None,
            "peak_working_tokens": None, "compactions": 0, "structured_compactions": 0,
            "checkpoints": [], "worker_usage": {}, "lead_usage": {}, "lead_calls": [], "spawned_agents": 0}


LEAD_LIMIT_SOURCES = ("cli", "task", "manifest", "policy", "env")
LEAD_LIMIT_STATES = ("set", "reached")
LEAD_LIMIT_STOP_REASON = "LEAD_CALL_LIMIT"


def lead_call_count(context: dict, event: dict | None = None) -> int:
    """The run's lead call count: the larger of the recorded `lead_calls` and the extension's own authoritative
    count (`calls_seen`, from its limit events), so a lost telemetry write cannot undercount."""
    limit = context.get("lead_call_limit") or {}
    seen = [len(context.get("lead_calls") or []), limit.get("calls_seen") or 0]
    if event is not None and event.get("calls") is not None:
        seen.append(_count(event["calls"], "lead call count"))
    return max(seen)


def _mid_integration(parent: dict) -> bool:
    """The run stopped (or crashed) with a current wave integrating, or a lead-call stop recorded that it did."""
    limit = (parent.get("context") or {}).get("lead_call_limit") or {}
    return bool(limit.get("mid_integration")) or _integrating(parent)


def _integrating(parent: dict) -> bool:
    phases = parent.get("phases") or []
    return any(wave.get("status") == "integrating" and _wave_is_current(phases, wave)
               for wave in parent.get("waves") or [])


def _lead_limit_event(parent: dict, event: dict) -> None:
    """Record the lead-call limit and what the lifecycle extension did about it.

    `lead_limit` `set` records the effective limit, its source and the warning threshold; `reached` records the
    call that used the last allowed call (tools are then limited to status and finish). `lead_call_warning`
    records the one convergence warning. `lead_call_limit_reached` is the stop: the run stays IN_PROGRESS with
    `stopped_reason: LEAD_CALL_LIMIT` and a fresh resume checkpoint, except mid-integration, where the
    pre-integration checkpoint is kept so a resume reports drift. Events may carry the extension's own `calls`
    count. Written only by the lifecycle extension, never by the lead's own event payload.
    """
    context = parent.setdefault("context", empty_context())
    kind = event["kind"]
    context.setdefault("lead_calls", [])
    calls = lead_call_count(context, event)
    if kind == "lead_limit":
        state = event["state"]
        if state not in LEAD_LIMIT_STATES:
            raise ParentRunError("invalid lead limit state")
        if state == "set":
            maximum, warn_at = event.get("max_lead_calls"), event.get("warn_at")
            if type(maximum) is not int or maximum < 1 or event.get("source") not in LEAD_LIMIT_SOURCES:
                raise ParentRunError("invalid lead call limit", error_code="MAX_LEAD_CALLS_INVALID")
            if warn_at is not None and (type(warn_at) is not int or not 1 <= warn_at < maximum):
                raise ParentRunError("invalid lead call warning threshold", error_code="LEAD_CALLS_WARN_AT_INVALID")
            previous = context.get("lead_call_limit") or {}
            pinned = os.environ.get("PI_ORCHESTRATION_MAX_LEAD_CALLS")
            if previous and pinned and (pinned != str(maximum) or os.environ.get(
                    "PI_ORCHESTRATION_MAX_LEAD_CALLS_SOURCE", event["source"]) != event["source"]):
                # The launcher pinned the limit in the environment: a later set that differs is probably not the
                # extension's (a forged raise). Keep the recorded limit and record the refusal. This is best-effort
                # only: the lead's bash inherits the environment and can override the variable. The authoritative
                # resume check is the launcher's execution record (headless_run._launch_locked); an interactive run
                # has no launcher record and therefore no exhausted check on resume.
                previous.setdefault("refused_sets", []).append({"max_lead_calls": maximum, "source": event["source"]})
                del previous["refused_sets"][:-10]
                return
            # A resume sets the limit again: the call count carries over, and a raised limit clears the stop.
            context["lead_call_limit"] = {
                "max_lead_calls": maximum, "source": event["source"], "warn_at": warn_at,
                "warned_at_call": previous.get("warned_at_call") if warn_at is not None and previous.get("warn_at") == warn_at else None,
                "calls_at_limit": previous.get("calls_at_limit") if calls >= maximum else None,
                "calls_seen": calls, "stopped": False, "stopped_reason": None,
                "mid_integration": bool(previous.get("mid_integration")),
                **({"refused_sets": previous["refused_sets"]} if previous.get("refused_sets") else {}),
                "calls_at_stop": previous.get("calls_at_stop")}
            return
        limit = context.get("lead_call_limit")
        if limit is None or set(event) - {"kind", "state", "calls"}:
            raise ParentRunError("no lead call limit is set for this run")
        limit["calls_seen"] = calls
        if limit["calls_at_limit"] is None:
            limit["calls_at_limit"] = calls
        return
    limit = context.get("lead_call_limit")
    if limit is None or set(event) - {"kind", "calls"}:
        raise ParentRunError("no lead call limit is set for this run")
    limit["calls_seen"] = calls
    if kind == "lead_call_warning":
        if limit["warned_at_call"] is None:
            limit["warned_at_call"] = calls
        return
    # lead_call_limit_reached: leave the run resumable, never terminal.
    limit.update({"stopped": True, "stopped_reason": LEAD_LIMIT_STOP_REASON, "calls_at_stop": calls})
    if limit["calls_at_limit"] is None:
        limit["calls_at_limit"] = min(calls, limit["max_lead_calls"])
    if _integrating(parent):
        # A wave is mid-integration: the checkpoint stays at the pre-integration state, so the resume sees the
        # partial merge as drift and needs reconciliation (#40's crash-mid-integration rule).
        limit["mid_integration"] = True
    else:
        _checkpoint(parent, reason="lead_call_limit", phase=None)


# Repeated ineffective actions (#48). A failure signature is (task, step, route epoch, route, failure code,
# checkout HEAD, declared-input digest): deterministic and structured, never free text. Prerequisite codes
# (an unresolved input or backend, which scientific validation may legitimately hit again and again) block the
# step with their own code and never count toward a loop.
REPEATED_ACTION_CODE = "REPEATED_INEFFECTIVE_ACTION"
DEFAULT_FAILURE_RETRY_BUDGET = 2
MAX_FAILURE_RETRY_BUDGET = 1000
FAILURE_BUDGET_SOURCES = ("cli", "task", "manifest", "policy", "default", "env")
MAX_FAILURE_SIGNATURES = 100
PREREQUISITE_CODES = frozenset({"APPROVED_PILOT_INPUTS_UNAVAILABLE", "PREREQUISITE_UNMET",
                                "MODEL_BACKEND_UNAVAILABLE", "MODEL_AUTH_UNAVAILABLE",
                                "WORKER_SANDBOX_UNAVAILABLE"})
PREREQUISITE_UNCHANGED_CODE = "PREREQUISITE_UNCHANGED"


def is_prerequisite(code: str, blocker_kind: str | None = None) -> bool:
    """A blocker the worker declared a prerequisite (`blocker_kind: prerequisite`) or a code in the closed
    `PREREQUISITE_CODES` set. Codes are worker-chosen, so no naming pattern is trusted."""
    return blocker_kind == "prerequisite" or code in PREREQUISITE_CODES


def failure_signature_digest(task_id: str, step_id: str, epoch: int, route: str | None, code: str,
                             head: str | None, inputs_digest: str | None) -> str:
    return hashlib.sha256(json.dumps([task_id, step_id, epoch, route, code, head, inputs_digest],
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _step_state(parent: dict, event: dict) -> tuple[dict, str, int, str | None, str | None, str | None]:
    phase = _phase(parent, event["phase"])
    step_id = _safe(event.get("step_id"), ID_RE, "step id")
    head = _safe(event.get("head"), COMMIT_RE, "head")
    inputs_digest = event.get("inputs_digest")
    if step_id is None or (inputs_digest is not None and (
            not isinstance(inputs_digest, str) or not DIGEST_RE.fullmatch(inputs_digest))):
        raise ParentRunError("invalid failure event", error_code="PARENT_EVENT_FIELDS_INVALID")
    epoch = len(phase.get("escalations") or [])
    route = (phase.get("escalations") or [{}])[-1].get("to_route") or phase["route"]
    return phase, step_id, epoch, route, head, inputs_digest


def _find_worker(phase: dict, step_id: str, epoch: int) -> dict | None:
    return next((item for item in phase["workers"]
                 if item["step_id"] == step_id and item.get("route_epoch", 0) == epoch), None)


def _override(parent: dict, phase: dict, worker: dict, epoch: int, to_status: str, code: str | None,
              reason: str) -> None:
    """Append an extension override of a terminal worker record; silently skipped past the bounds."""
    history = [item for item in parent.get("worker_overrides") or []
               if (item["phase_id"], item["step_id"], item["route_epoch"]) == (phase["id"], worker["step_id"], epoch)]
    if len(history) >= MAX_OVERRIDES_PER_WORKER or len(parent.get("worker_overrides") or []) >= MAX_WORKER_OVERRIDES:
        return
    parent.setdefault("worker_overrides", []).append({
        "phase_id": phase["id"], "step_id": worker["step_id"], "route_epoch": epoch,
        "from_status": worker["status"], "from_blocker_code": worker.get("blocker_code"),
        "to_status": to_status, "blocker_code": code, "phase_status": phase["status"],
        "by": "extension", "reason": reason, "at": _now()})


def _block_step(parent: dict, phase: dict, step_id: str, epoch: int, code: str, reason: str) -> None:
    """Make the step's worker blocked with `code`: directly when it is open, as a recorded override when it
    failed. A blocked or completed worker is left as recorded; the phase and the run are never touched."""
    worker = _find_worker(phase, step_id, epoch)
    if worker is None:
        worker = {"step_id": step_id, "model": None, "backend": None, "backend_model": None, "status": "not_started",
                  "route_epoch": epoch, "blocker_code": None, "installed_backend_version": None,
                  "required_backend_version": None}
        phase["workers"].append(worker)
    if worker["status"] == "failed":
        _override(parent, phase, worker, epoch, "blocked", code, reason)
    elif worker["status"] == "blocked" and reason == "repeated_ineffective_action" and worker.get("blocker_code") != code:
        # Blocked earlier for another reason (a prerequisite): the refusal of the latest start is on the record.
        _override(parent, phase, worker, epoch, "blocked", code, "retry_gate")
    elif worker["status"] not in {"not_started", "in_progress"}:
        return
    worker["status"] = "blocked"
    worker["blocker_code"] = code


def _signatures(parent: dict) -> list[dict]:
    return parent.setdefault("failure_signatures", [])


def _clear_signatures(parent: dict, task_id: str, step_id: str, epoch: int) -> None:
    """A successful retry of the step clears its signatures (all HEADs and inputs of that route epoch)."""
    if parent.get("failure_signatures"):
        parent["failure_signatures"] = [item for item in parent["failure_signatures"]
                                        if (item["task_id"], item["step_id"], item["route_epoch"]) != (task_id, step_id, epoch)]
        if not parent["failure_signatures"]:
            del parent["failure_signatures"]


# Worker sandbox (#63): the posture the lifecycle extension applied to the run's Claude workers. `enabled` is the
# default; `opted_out` is only ever the user's explicit PI_ORCHESTRATOR_WORKER_SANDBOX=0 and stays on the record.
WORKER_SANDBOX_STATES = ("enabled", "opted_out")
WORKER_SANDBOX_SOURCES = ("default", "env")
# Where the widening came from (tools/worker_sandbox_policy.py): the default branch on GitHub, no policy there,
# a failed read (nothing widened) or an invalid policy (nothing widened).
WORKER_SANDBOX_POLICY_SOURCES = ("default_branch", "default", "unavailable", "invalid")
WORKER_SANDBOX_USER_KEYS = ("sandbox.excludedCommands", "sandbox.filesystem.allowWrite", "sandbox.network.allowedDomains")
SANDBOX_DOMAIN_RE = re.compile(r"^(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?"
                               r"(:([1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?$")
SANDBOX_CACHE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$")
POLICY_COMMIT_RE = re.compile(r"^[0-9a-f]{40,64}$")
MAX_WORKER_SANDBOX_ENTRIES = 50


def _worker_sandbox_event(parent: dict, event: dict) -> dict:
    """Record the run's worker sandbox posture and return the widening workers may actually use.

    The first entry pins the run's widening (allowlisted hosts, cache directories). A later entry (a resume)
    may narrow it but never widen it: hosts or directories beyond the pin are dropped from the effective lists
    and recorded as `refused_allowed_domains` / `refused_cache_directories`, next to what was kept. Consecutive
    identical entries are kept once, so an opt-out at any point of the run stays visible. Written only by the
    lifecycle extension.
    """
    if event["state"] not in WORKER_SANDBOX_STATES or event["source"] not in WORKER_SANDBOX_SOURCES:
        raise ParentRunError("invalid worker sandbox posture", error_code="PARENT_EVENT_FIELDS_INVALID")
    if event["state"] == "opted_out" and event["source"] != "env":
        raise ParentRunError("a worker sandbox opt-out must be explicit", error_code="PARENT_EVENT_FIELDS_INVALID")
    policy_source = event.get("policy_source", "default")
    if policy_source not in WORKER_SANDBOX_POLICY_SOURCES:
        raise ParentRunError("invalid worker sandbox policy source", error_code="PARENT_EVENT_FIELDS_INVALID")
    requested = {}
    for field, pattern, limit in (("allowed_domains", SANDBOX_DOMAIN_RE, 50), ("cache_directories", SANDBOX_CACHE_RE, 20)):
        value = event.get(field, [])
        if (not isinstance(value, list) or len(value) > limit
                or not all(isinstance(item, str) and pattern.fullmatch(item) for item in value)):
            raise ParentRunError(f"invalid worker sandbox {field}", error_code="PARENT_EVENT_FIELDS_INVALID")
        requested[field] = list(dict.fromkeys(value))
    commit = event.get("policy_commit")
    if commit is not None and (not isinstance(commit, str) or not POLICY_COMMIT_RE.fullmatch(commit)):
        raise ParentRunError("invalid worker sandbox policy commit", error_code="PARENT_EVENT_FIELDS_INVALID")
    drift = event.get("local_drift", False)
    user_keys = event.get("user_settings_widening", [])
    if (type(drift) is not bool or not isinstance(user_keys, list)
            or not all(key in WORKER_SANDBOX_USER_KEYS for key in user_keys)):
        raise ParentRunError("invalid worker sandbox record fields", error_code="PARENT_EVENT_FIELDS_INVALID")
    history = parent.setdefault("worker_sandbox", [])
    pinned = history[0] if history else None
    entry = {"state": event["state"], "source": event["source"], "policy_source": policy_source,
             "policy_commit": commit, "local_drift": drift, "user_settings_widening": list(dict.fromkeys(user_keys))}
    for field in ("allowed_domains", "cache_directories"):
        allowed = requested[field] if pinned is None else [item for item in requested[field] if item in pinned[field]]
        entry[field] = allowed
        refused = [item for item in requested[field] if item not in allowed]
        if refused:
            entry[f"refused_{field}"] = refused
    effective = {"allowed_domains": entry["allowed_domains"], "cache_directories": entry["cache_directories"]}
    if not (history and {key: value for key, value in history[-1].items() if key != "at"} == entry):
        history.append({"at": datetime.now(timezone.utc).isoformat(), **entry})
        # Keep the pinning first entry when trimming.
        if len(history) > MAX_WORKER_SANDBOX_ENTRIES:
            del history[1:len(history) - MAX_WORKER_SANDBOX_ENTRIES + 1]
    return effective


SCOPE_CODES = {"drift": "WORKER_SCOPE_VIOLATION", "unverifiable": "WORKER_SCOPE_UNVERIFIABLE"}
SCOPE_STAGES = {"before", "after"}
MAX_SCOPE_CHECKS = 50
SCOPE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
SCOPE_FIELDS = ("stage", "verdict", "latched", "phase", "task_id", "step_id", "tool", "before_digest", "after_digest",
                "changed_count", "operation", "suboperation", "error_kind", "exit_code", "signal", "elapsed_ms",
                "deadline_ms", "timeout_ms")


def _scope_check_event(parent: dict, event: dict) -> None:
    """Record one parent-checkout scope check that failed, written only by the lifecycle extension.

    `drift`: complete before and after digests differ (WORKER_SCOPE_VIOLATION); the checkout changed while a worker
    call was in flight, and which process changed it is not established. `unverifiable`: a snapshot could not be
    taken (WORKER_SCOPE_UNVERIFIABLE); nothing is claimed about a change. A `latched` entry (an after-call check)
    refuses COMPLETED for the rest of the run and is reported by `status` as `scope_latch`; a `before` failure only
    refused that one call. Metadata only: digests, counts, the failing operation and its exit status and timings;
    never paths, Git output or file contents.
    """
    verdict, stage, latched = event["verdict"], event["stage"], event["latched"]
    if verdict not in SCOPE_CODES or stage not in SCOPE_STAGES or type(latched) is not bool or (latched and stage != "after"):
        raise ParentRunError("invalid scope check", error_code="PARENT_EVENT_FIELDS_INVALID")

    def optional(field: str, check) -> Any:
        value = event.get(field)
        if value is not None and not check(value):
            raise ParentRunError(f"invalid scope check {field}", error_code="PARENT_EVENT_FIELDS_INVALID")
        return value

    def count(value: Any) -> bool:
        return type(value) is int and 0 <= value <= 10**9

    def token(value: Any) -> bool:
        return isinstance(value, str) and bool(SCOPE_TOKEN_RE.fullmatch(value))

    def digest(value: Any) -> bool:
        return isinstance(value, str) and bool(DIGEST_RE.fullmatch(value))

    entry = {"at": _now(), "code": SCOPE_CODES[verdict], "stage": stage, "verdict": verdict, "latched": latched,
             "phase": optional("phase", lambda value: isinstance(value, str) and bool(ID_RE.fullmatch(value))),
             "task_id": optional("task_id", lambda value: isinstance(value, str) and bool(ID_RE.fullmatch(value))),
             "step_id": optional("step_id", lambda value: isinstance(value, str) and bool(ID_RE.fullmatch(value))),
             "tool": optional("tool", token),
             "before_digest": optional("before_digest", digest), "after_digest": optional("after_digest", digest),
             "changed_count": optional("changed_count", count),
             "operation": optional("operation", token), "suboperation": optional("suboperation", token),
             "error_kind": optional("error_kind", token),
             "exit_code": optional("exit_code", lambda value: type(value) is int and -1024 <= value <= 1024),
             "signal": optional("signal", token),
             "elapsed_ms": optional("elapsed_ms", count), "deadline_ms": optional("deadline_ms", count),
             "timeout_ms": optional("timeout_ms", count)}
    # Drift is two complete digests that differ; unverifiable never carries an after digest.
    if verdict == "drift" and (entry["before_digest"] is None or entry["after_digest"] is None
                               or entry["before_digest"] == entry["after_digest"] or entry["error_kind"] is not None):
        raise ParentRunError("drift needs two different complete digests", error_code="PARENT_EVENT_FIELDS_INVALID")
    if verdict == "unverifiable" and (entry["after_digest"] is not None or entry["error_kind"] is None):
        raise ParentRunError("an unverifiable check has a failure and no after digest", error_code="PARENT_EVENT_FIELDS_INVALID")
    if latched and entry["before_digest"] is None:
        raise ParentRunError("a latched check compares with a before digest", error_code="PARENT_EVENT_FIELDS_INVALID")
    checks = parent.setdefault("scope_checks", [])
    checks.append(entry)
    if len(checks) > MAX_SCOPE_CHECKS:
        # Never drop the first latched entry: it is what refuses COMPLETED.
        first = next((index for index, item in enumerate(checks) if item["latched"]), None)
        drop = next(index for index in range(len(checks)) if index != first)
        del checks[drop]


def scope_latch(parent: dict) -> str | None:
    """The blocker of the first latched scope check, or None."""
    return next((item["code"] for item in parent.get("scope_checks") or [] if item.get("latched")), None)


def _failure_event(parent: dict, event: dict) -> None:
    """Record one structured failure of a worker step, written only by the lifecycle extension.

    A prerequisite blocker (see `is_prerequisite`) blocks the step with its own code, is recorded with kind
    `prerequisite` and never counts. Anything else counts toward its signature; the loop gate is `retry_gate`.
    """
    phase, step_id, epoch, route, head, inputs_digest = _step_state(parent, event)
    code = _safe(event.get("code"), CODE_RE, "failure code")
    blocker_kind = event.get("blocker_kind")
    if code is None or blocker_kind not in (None, "prerequisite"):
        raise ParentRunError("invalid failure event", error_code="PARENT_EVENT_FIELDS_INVALID")
    if code == REPEATED_ACTION_CODE:
        return  # the gate's own outcome is never a failure to count
    prerequisite = is_prerequisite(code, blocker_kind)
    digest = failure_signature_digest(phase["id"], step_id, epoch, route, code, head, inputs_digest)
    entries = _signatures(parent)
    now = _now()
    entry = next((item for item in entries if item["digest"] == digest), None)
    if entry is None:
        entry = {"digest": digest, "kind": "prerequisite" if prerequisite else "failure", "task_id": phase["id"],
                 "step_id": step_id, "route_epoch": epoch, "route": route, "code": code, "head": head,
                 "inputs_digest": inputs_digest, "count": 0, "first_at": now, "last_at": now, "blocked": False}
    else:
        entries.remove(entry)  # most recently updated last, so eviction drops the stalest
    entry["count"] += 1
    entry["last_at"] = now
    entries.append(entry)
    while len(entries) > MAX_FAILURE_SIGNATURES:
        victim = next((item for item in entries if not item["blocked"]), entries[0])
        entries.remove(victim)
    if prerequisite:
        _block_step(parent, phase, step_id, epoch, code, "prerequisite_blocker")
        worker = _find_worker(phase, step_id, epoch)
        entry["blocked"] = bool(worker and worker["status"] == "blocked" and worker.get("blocker_code") == code)


def _retry_gate_event(parent: dict, event: dict) -> dict:
    """Decide, before a worker starts, whether its step may start again.

    Refused with PREREQUISITE_UNCHANGED: the step is blocked by an unresolved prerequisite and neither its HEAD
    nor its declared inputs changed (a prerequisite is recorded as blocked, not looped on).
    Refused with REPEATED_INEFFECTIVE_ACTION: some counted signature of this task, step and route epoch, at this very HEAD and
    input digest, failed more than `retry_budget` times (the first failure plus that many retries). The step is
    recorded blocked with REPEATED_INEFFECTIVE_ACTION; the phase, the other tasks and the run are untouched.
    Otherwise a step an earlier refusal blocked is reopened as failed (HEAD or inputs changed) so the start can
    retry it.
    """
    phase, step_id, epoch, route, head, inputs_digest = _step_state(parent, event)
    budget, source = event.get("retry_budget"), event.get("source")
    if type(budget) is not int or not 0 <= budget <= MAX_FAILURE_RETRY_BUDGET:
        raise ParentRunError("invalid failure retry budget", error_code="FAILURE_RETRY_BUDGET_INVALID")
    if source not in FAILURE_BUDGET_SOURCES:
        raise ParentRunError("invalid failure retry budget source", error_code="FAILURE_RETRY_BUDGET_INVALID")
    parent["failure_retry_budget"] = {"retry_budget": budget, "source": source}
    mine = [item for item in parent.get("failure_signatures") or []
            if (item["task_id"], item["step_id"], item["route_epoch"]) == (phase["id"], step_id, epoch)]
    # An unknown HEAD (the lookup failed) is "no state change": it matches any recorded HEAD, so it can neither
    # reset a count nor reopen a blocked step.
    same_state = [item for item in mine if (head is None or item["head"] == head) and item["inputs_digest"] == inputs_digest]
    worker = _find_worker(phase, step_id, epoch)
    stuck = [item for item in same_state if item["kind"] == "prerequisite" and item["blocked"]
             and worker is not None and worker["status"] == "blocked" and worker.get("blocker_code") == item["code"]]
    if stuck:
        hit = max(stuck, key=lambda item: item["last_at"])
        return {"refused": True, "code": PREREQUISITE_UNCHANGED_CODE, "failure_code": hit["code"],
                "signature": hit["digest"], "count": hit["count"], "retry_budget": budget, "step_id": step_id,
                "task_id": phase["id"]}
    exhausted = [item for item in same_state if item["kind"] == "failure" and item["count"] > budget]
    if exhausted:
        hit = max(exhausted, key=lambda item: item["count"])
        hit["blocked"] = True
        _block_step(parent, phase, step_id, epoch, REPEATED_ACTION_CODE, "repeated_ineffective_action")
        return {"refused": True, "code": REPEATED_ACTION_CODE, "failure_code": hit["code"], "signature": hit["digest"],
                "count": hit["count"], "retry_budget": budget, "step_id": step_id, "task_id": phase["id"]}
    if worker is not None and worker["status"] == "blocked":
        blocked = [item for item in mine if item["blocked"]]
        previous = max(blocked, key=lambda item: item["last_at"]) if blocked else None
        # An unknown HEAD is no change by itself, but changed inputs still reopen the step (else its result
        # write would be a no-op on a blocked worker).
        changed = previous is not None and (head is not None or previous["inputs_digest"] != inputs_digest)
        if changed and worker.get("blocker_code") in {REPEATED_ACTION_CODE, previous["code"]}:
            _override(parent, phase, worker, epoch, "failed", previous["code"], "state_changed")
            worker["status"] = "failed"
            worker["blocker_code"] = previous["code"]
            for item in blocked:
                item["blocked"] = False
    return {"refused": False, "retry_budget": budget}


def _count(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ParentRunError(f"invalid {field}")
    return value


def _context_event(parent: dict, event: dict) -> None:
    context = parent.setdefault("context", empty_context())
    if "starting_commit" in event:
        value = event["starting_commit"]
        if value is not None:
            _safe(value, COMMIT_RE, "starting commit")
        if context["starting_commit"] is not None and value != context["starting_commit"]:
            raise ParentRunError("starting commit conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
        context["starting_commit"] = value
    if "baseline_tokens" in event:
        value = _count(event["baseline_tokens"], "baseline tokens")
        if context["baseline_tokens"] is not None and value != context["baseline_tokens"]:
            raise ParentRunError("baseline conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
        context["baseline_tokens"] = value
    for key, peak in (("context_tokens", "peak_context_tokens"), ("working_tokens", "peak_working_tokens")):
        if key in event:
            value = _count(event[key], key)
            context[peak] = max(value, context[peak] or 0)
    if "compaction" in event:
        compaction = event["compaction"]
        if (not isinstance(compaction, dict) or compaction.get("reason") not in COMPACTION_REASONS
                or type(compaction.get("structured")) is not bool
                or set(compaction) - {"sequence", "reference", "reason", "tokens_before", "structured"}):
            raise ParentRunError("invalid compaction event")
        tokens_before = compaction.get("tokens_before")
        if tokens_before is not None:
            _count(tokens_before, "tokens before")
        context["compactions"] += 1
        if compaction["structured"]:
            sequence = _count(compaction.get("sequence"), "checkpoint sequence")
            reference = _safe(compaction.get("reference"), REFERENCE_RE, "checkpoint reference")
            if reference is None or sequence != len(context["checkpoints"]) + 1:
                raise ParentRunError("checkpoint sequence is not contiguous")
            context["structured_compactions"] += 1
            context["checkpoints"].append({"sequence": sequence, "reference": reference,
                                           "reason": compaction["reason"],
                                           "tokens_before": tokens_before})


def _event_priced(event: dict, cost) -> bool:
    """An event is fully priced when it carries a cost, and that cost is not zero despite tokens."""
    if cost is None:
        return False
    return not (cost == 0 and any((event.get(field) or 0) > 0 for field in USAGE_COUNTERS if field != "duration_ms"))


def _track_partial_counts(bucket: dict, event: dict, previous: bool) -> None:
    # Entirely absent counters are already null. Flag a mixture of observed and
    # missing samples before aggregation loses the difference, in either order.
    if previous:
        for field in ("input_tokens", "output_tokens", "cache_write_tokens", "cached_tokens"):
            if (bucket.get(field) is None) != (event.get(field) is None):
                missing = bucket.setdefault("partial_counts", [])
                if field not in missing:
                    missing.append(field)


def _usage_event(parent: dict, event: dict) -> None:
    backend = event.get("backend")
    if backend not in USAGE_BACKENDS:
        raise ParentRunError("invalid usage backend")
    context = parent.setdefault("context", empty_context())
    usage = context["worker_usage"].setdefault(
        backend, {"invocations": 0, "total_tokens_complete": True,
                  **{counter: None for counter in USAGE_COUNTERS if counter != "cache_write_tokens"}})
    _track_partial_counts(usage, event, usage["invocations"] > 0)
    usage["invocations"] += 1
    if event.get("total_tokens") is None:
        usage["total_tokens_complete"] = False
    for counter in USAGE_COUNTERS:
        # Unobserved counters stay null; observed ones accumulate.
        if event.get(counter) is not None:
            usage[counter] = (usage.get(counter) or 0) + _count(event[counter], counter)
    # Backend-reported list-price estimate (Claude Code `total_cost_usd`); absent until observed.
    cost = event.get("estimated_cost_usd")
    if cost is not None:
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
            raise ParentRunError("invalid estimated cost")
        usage["estimated_cost_usd"] = round(usage.get("estimated_cost_usd", 0) + cost, 6)
    # Like total_tokens_complete: false once any event could not be priced.
    usage["cost_complete"] = usage.get("cost_complete", True) and _event_priced(event, cost)


def _clean_integration_snapshot(parent: dict, path: str | None = None) -> str | None:
    """Commit and branch identity only when the entire visible checkout is clean and verifiable.

    A dirty or unreadable baseline may still integrate, but cannot be aborted automatically.
    Checking the index flags prevents Git from concealing modifications; operation markers
    prevent a clean-looking but unfinished merge or rebase from being accepted.
    """
    checkpoint = parent.get("checkpoint") or {}
    path = path or checkpoint.get("worktree")
    if not isinstance(path, str):
        return None
    root = Path(path)
    status = session_scope._git_out(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    flags = session_scope._git_out(root, "ls-files", "-v", "-z")
    if status != b"" or flags is None:
        return None
    if any(entry[:1].islower() or entry[:1] == b"S" for entry in flags.split(b"\0") if entry):
        return None
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        location = session_scope._git_out(root, "rev-parse", "--git-path", name)
        if location is None:
            return None
        try:
            target = Path(os.fsdecode(location.rstrip(b"\n")))
            if not target.is_absolute():
                target = root / target
            if target.exists():
                return None
        except (OSError, ValueError):
            return None
    try:
        live = capture_checkout(root)
        if live["head"] is None:
            # Unborn repositories are clean but cannot identify a recoverable baseline.
            return None
        identity = json.dumps(live, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()
    except (UnicodeError, OSError, ValueError):
        return None


def _wave_event(parent: dict, event: dict) -> None:
    """Record wave membership: which routed tasks (phases) ran concurrently, and its integration state."""
    wave_id = _safe(event.get("wave_id"), ID_RE, "wave id")
    task_ids = event.get("task_ids")
    if (wave_id is None or not isinstance(task_ids, list) or not task_ids
            or len(set(map(str, task_ids))) != len(task_ids)):
        raise ParentRunError("invalid wave event")
    for task_id in task_ids:
        _safe(task_id, ID_RE, "wave task id")
    status = event.get("status")
    if status not in WAVE_EVENT_STATUSES:
        raise ParentRunError("invalid wave status", error_code="PARENT_WAVE_STATUS_INVALID")
    if "integration_path" in event and status != "integrating":
        raise ParentRunError("integration path is only accepted at integration start", error_code="INTEGRATION_WORKTREE_INVALID")
    if status in {"integrating", "integrated"}:
        pending = [task_id for task_id in task_ids
                   if any(phase["id"] == task_id and phase.get("escalations")
                          and not phase["escalations"][-1].get("confirmed") for phase in parent["phases"])]
        if pending:
            # An unconfirmed escalation (a PATH_FLOOR re-route included) means the work that ran is not on the route
            # the task now requires: integrating it would merge underrated work.
            raise ParentRunError("wave task still requires a re-route: " + ", ".join(pending[:12]),
                                 error_code="PARENT_ROUTE_RECHECK_REQUIRED")
    waves = parent.setdefault("waves", [])
    wave = next((item for item in waves if item["id"] == wave_id), None)
    if wave is None:
        if status != "declared":
            raise ParentRunError("wave was never declared", error_code="PARENT_WAVE_TRANSITION_INVALID")
        wave = {"id": wave_id, "task_ids": list(task_ids), "status": status}
        waves.append(wave)
    elif wave["task_ids"] != task_ids:
        raise ParentRunError("wave tasks conflict with prior event", error_code="PARENT_EVENT_CONFLICT")
    elif wave["status"] == "abandoned" or WAVE_STATUSES.index(status) < WAVE_STATUSES.index(wave["status"]):
        raise ParentRunError("wave cannot move backwards", error_code="PARENT_WAVE_TRANSITION_INVALID")
    if status == "integrating" and wave["status"] == "integrating" and "integration_path" in event:
        if event["integration_path"] != wave.get("integration_path"):
            raise ParentRunError("integration checkout cannot change", error_code="INTEGRATION_WORKTREE_INVALID")
    if status == "abandoned":
        current = _clean_integration_snapshot(parent, wave.get("integration_path"))
        if (wave["status"] != "integrating" or not wave.get("integration_snapshot")
                or current is None or current != wave["integration_snapshot"]):
            raise ParentRunError("integration checkout cannot be verified as restored", error_code="INTEGRATION_RESTORE_REQUIRED")
    if status == "integrating" and wave["status"] != "integrating":
        path = event.get("integration_path")
        if path is not None:
            target = (parent.get("checkpoint") or {}).get("worktree")
            if not isinstance(path, str) or not isinstance(target, str):
                raise ParentRunError("invalid integration worktree", error_code="INTEGRATION_WORKTREE_INVALID")
            checked = session_scope.worktree(target, path)
            if not checked.get("ok"):
                raise ParentRunError("invalid integration worktree", error_code="INTEGRATION_WORKTREE_INVALID")
            wave["integration_path"] = checked["path"]
        digest = _clean_integration_snapshot(parent, path)
        if digest is not None:
            wave["integration_snapshot"] = digest
    wave["status"] = status
    for task_id in task_ids:
        task_phase = _phase(parent, task_id)
        task_phase["wave_id"] = wave_id
        if status == "integrated":
            task_phase.pop("workspace_bound", None)  # merged: its bound worktrees (every epoch) are covered


def _path_floor_matches(value: Any) -> list[dict]:
    """Closed, bounded copy of path-floor matches (routing_engine.match_path_floors) for the record."""
    floor_fields = set(engine.ORDERED_OVERRIDE_FIELDS) | set(engine.SAFETY_OVERRIDE_FIELDS)
    keys = {"source", "rule", "patterns", "floors", "matched_paths", "matched_path_count"}
    if not isinstance(value, list) or len(value) > MAX_PATH_FLOOR_RULES:
        raise ParentRunError("invalid path floor matches", error_code="PARENT_DIFF_FLOORS_INVALID")
    matches = []
    for item in value:
        if (not isinstance(item, dict) or set(item) != keys or item["source"] not in {"builtin", "project"}
                or type(item["rule"]) is not int
                or not 0 <= item["rule"] < MAX_PATH_FLOOR_RULES or type(item["matched_path_count"]) is not int
                or not isinstance(item["floors"], dict) or not item["floors"] or set(item["floors"]) - floor_fields
                or any(type(floor) not in (str, int, bool) for floor in item["floors"].values())):
            raise ParentRunError("invalid path floor match", error_code="PARENT_DIFF_FLOORS_INVALID")
        texts = {}
        for field, limit in (("patterns", 32), ("matched_paths", engine.PATH_FLOOR_MATCHED_PATHS_LIMIT)):
            entries = item[field]
            if (not isinstance(entries, list) or not entries or len(entries) > limit
                    or not all(isinstance(entry, str) and 0 < len(entry) <= 4096 and not CONTROL_RE.search(entry)
                               for entry in entries)):
                raise ParentRunError("invalid path floor match", error_code="PARENT_DIFF_FLOORS_INVALID")
            texts[field] = [_mask_secrets(entry) for entry in entries]
        if item["matched_path_count"] < len(texts["matched_paths"]):
            raise ParentRunError("invalid path floor match", error_code="PARENT_DIFF_FLOORS_INVALID")
        matches.append({"source": item["source"], "rule": item["rule"], "patterns": texts["patterns"],
                        "floors": dict(item["floors"]),
                        "matched_paths": texts["matched_paths"], "matched_path_count": item["matched_path_count"]})
    return matches


_ASSETS: list = []


def _routing_assets() -> "engine.PolicyAssets":
    """The orchestrator's own routing assets, loaded once: the parent re-runs the post-diff decision itself."""
    if not _ASSETS:
        try:
            _ASSETS.append(engine.load_policy_assets(ROOT))
        except engine.RoutingAssetError as exc:
            raise ParentRunError("routing policy is unavailable", error_code="PARENT_POLICY_UNAVAILABLE") from exc
    return _ASSETS[0]


def _escalation_capacity(phase: dict) -> None:
    if len(phase.get("escalations") or []) >= MAX_ESCALATIONS_PER_PHASE:
        raise ParentRunError(f"phase {phase['id']} already changed route {MAX_ESCALATIONS_PER_PHASE} times; "
                             "finish the run PARTIAL or BLOCKED", error_code="PARENT_ESCALATION_LIMIT")


def _route_result_for(phase: dict, result: Any) -> dict:
    if (not isinstance(result, dict) or not isinstance(result.get("classification"), dict)
            or not isinstance(result["classification"].get("base"), dict)
            or result["classification"]["base"].get("id") != phase["id"]):
        raise ParentRunError("the route result does not route this phase", error_code="PARENT_DIFF_FLOORS_INVALID")
    return result


def _confirm_path_floor_reroute(phase: dict, escalation: dict, event: dict) -> None:
    """A PATH_FLOOR re-route is confirmed only by a route result that covers the floored paths: the engine's post-diff
    check of that result against the recorded paths must pass. The same classification rerun without the paths (the
    same route, the same low capacity) is refused, and so is any route other than the one the engine required."""
    if "route_task_result" not in event:
        raise ParentRunError("a PATH_FLOOR re-route is confirmed only with its route_task result",
                             error_code=engine.CLASSIFICATION_UNDERRATED_BY_DIFF)
    result = _route_result_for(phase, event["route_task_result"])
    if result.get("selected_route") != event["route"] or event["route"] != escalation["to_route"]:
        raise ParentRunError("the route result is not the route the floored diff requires",
                             error_code=engine.CLASSIFICATION_UNDERRATED_BY_DIFF)
    verdict = engine.check_diff_path_floors(result, escalation.get("paths") or [], _routing_assets())
    if verdict["ok"] is not True or verdict["blocked"]:
        raise ParentRunError("the re-route does not cover the floored paths: add them to files_or_areas and rerun "
                             "route_task", error_code=engine.CLASSIFICATION_UNDERRATED_BY_DIFF)


def _diff_floors_event(parent: dict, event: dict) -> None:
    """Record the post-diff path-floor check of a task's bound worktree, and on an underrated diff require a re-route.

    `passed` only records which path floors the real diff matched (and the worktree HEAD checked). `underrated`
    carries the route result that ran and the floored changed paths; the parent re-runs
    routing_engine.check_diff_path_floors on them itself and accepts the event only when the engine says
    CLASSIFICATION_UNDERRATED_BY_DIFF with exactly the stated `to_route`. It then appends an unconfirmed `PATH_FLOOR`
    escalation from the current route to that route, keeping the floored paths and the required capacities. Like any
    escalation it starts a new route epoch and keeps the run IN_PROGRESS: `status` lists the phase in
    `reroute_phases`, the task's waves cannot integrate, worker dispatch waits for a rerun route_task, and COMPLETED is
    refused with PARENT_ROUTE_RECHECK_REQUIRED until a phase event confirms it with a route result that covers the
    floored paths (`_confirm_path_floor_reroute`). It is never a terminal finish. `to_route` may equal the current
    route (a capacity-only raise) or be any route earlier in the policy precedence, which is a tie-break order between
    matching routes, not a risk ranking.
    """
    phase = _phase(parent, event["phase"])
    status = event["status"]
    if status not in DIFF_FLOOR_STATUSES:
        raise ParentRunError("invalid diff floor check status", error_code="PARENT_DIFF_FLOORS_INVALID")
    matches = _path_floor_matches(event["matches"])
    head = event.get("head")
    if head is not None and (not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{7,64}", head)):
        raise ParentRunError("invalid checked worktree head", error_code="PARENT_DIFF_FLOORS_INVALID")
    epoch = len(phase.get("escalations") or [])
    current = (phase.get("escalations") or [{}])[-1].get("to_route") or phase["route"]
    entry = {"at": _now(), "status": status, "route_epoch": epoch, "route": current, "matches": matches}
    if head is not None:
        entry["head"] = head
    if event.get("operation") is not None:
        base, wave_id, digests = event.get("base"), event.get("wave_id"), event.get("path_digests")
        wave = next ( (w for w in parent.get("waves") or [] if w.get("id") == wave_id), None)
        if (status != "passed" or event["operation"] != "parent" or not isinstance(base, str)
                or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base)
                or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head)
                or not wave or wave.get("status") != "integrating" or phase["id"] not in wave["task_ids"]
                or not isinstance(digests, list) or len(digests) > 200
                or not all(isinstance(d, str) and re.fullmatch(r"[0-9a-f]{64}", d) for d in digests)
                or digests != sorted(set(digests))):
            raise ParentRunError("invalid parent diff evidence", error_code="PARENT_DIFF_FLOORS_INVALID")
        entry.update(operation="parent", base=base, wave_id=wave_id, path_digests=digests)
    elif set(event) & {"base", "wave_id", "path_digests"}:
        raise ParentRunError("invalid parent diff evidence", error_code="PARENT_DIFF_FLOORS_INVALID")
    if status == "underrated":
        if phase["status"] in {"completed", "blocked", "failed", "partial"} or current is None:
            raise ParentRunError("an underrated diff needs an open, routed phase", error_code="PARENT_DIFF_FLOORS_INVALID")
        paths = event.get("paths")
        if (not isinstance(paths, list) or not paths or len(paths) > MAX_ESCALATION_PATHS
                or not all(isinstance(path, str) and engine.normalize_repo_path(path) == path for path in paths)):
            raise ParentRunError("an underrated diff names its floored paths", error_code="PARENT_DIFF_FLOORS_INVALID")
        result = _route_result_for(phase, event.get("route_task_result"))
        verdict = engine.check_diff_path_floors(result, paths, _routing_assets())
        required = verdict.get("required") or {}
        if (verdict["ok"] is not True or verdict["blocked"] is not True or not matches
                or result.get("selected_route") != current or event.get("from_route") != current
                or event.get("to_route") != required.get("route")
                or event.get("capacity_raised") is not verdict["capacity_raised"]):
            raise ParentRunError("the engine does not require this re-route", error_code="PARENT_DIFF_FLOORS_INVALID")
        _escalation_capacity(phase)
        to_route = required["route"]
        # The record keeps the engine's own matches, not the caller's.
        entry.update(to_route=to_route, capacity_raised=verdict["capacity_raised"] is True,
                     matches=_path_floor_matches(verdict["diff_path_floor_matches"]))
        phase.setdefault("escalations", []).append({"from_route": current, "to_route": to_route,
            "reason": PATH_FLOOR_REASON, "at": entry["at"], "confirmed": False, "paths": sorted(paths),
            "required_capacities": dict(required["capacities"])})
    elif set(event) & {"from_route", "to_route", "capacity_raised", "route_task_result", "paths"}:
        raise ParentRunError("a passed diff floor check names no re-route", error_code="PARENT_DIFF_FLOORS_INVALID")
    checks = phase.setdefault("diff_floor_checks", [])
    checks.append(entry)
    phase["diff_floor_checks"] = checks[-MAX_DIFF_FLOOR_CHECKS:]


def _topology(peak: int) -> str:
    return ("direct" if peak == 0 else "one_worker" if peak == 1 else "two_workers" if peak == 2
            else "three_to_four_workers" if peak <= 4 else "larger_team")


def delegation_metrics(record: dict, parent: dict, *, now: datetime | None = None) -> dict:
    """Observed delegation metrics of a parent run; empty when concurrency was never observed.

    `delegation_topology` comes from the peak number of concurrent worker
    calls. The serial estimate replaces the observed time with at least one
    worker running (`worker_active_ms`) by the sum of every worker call's
    duration, so `parallel_speedup = estimated_serial_time_ms / wall_clock_ms`
    is 1 for sequential workers and grows with overlap.
    """
    context = parent.get("context") or {}
    usage = context.get("worker_usage") or {}
    peak = context.get("peak_concurrent_workers")
    try:
        started = datetime.fromisoformat(str(record["started_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return {}
    wall = max(0, round(((now or datetime.now(timezone.utc)) - started).total_seconds() * 1000))
    metrics: dict[str, Any] = {"delegation_topology": None if peak is None and usage else _topology(peak or 0),
                               "wall_clock_ms": wall}
    workers = [worker for phase in parent.get("phases", []) for worker in phase.get("workers", [])
               if worker.get("status") != "not_started"]
    models = {worker["model"] for worker in workers if worker.get("model")}
    metrics["worker_model_mix"] = ("none" if not workers else "same_model" if len(models) == 1 and len(models) == len(workers)
                                   else "mixed_model" if len(models) > 1 else None)
    metrics["spawned_agents"] = context.get("spawned_agents", 0)
    lead = context.get("lead_usage") or {}
    metrics["lead_model"] = lead.get("model")
    for field in ("input_tokens", "output_tokens", "cached_tokens"):
        if lead.get(field) is not None:
            metrics[f"lead_{field}"] = lead[field]
        observed = [entry[field] for entry in usage.values() if entry.get(field) is not None]
        if observed:
            metrics[f"worker_{field}"] = sum(observed)
    # Providers differ on whether cached tokens are included in input. Only
    # aggregate their explicit totals; a missing participant keeps this unknown.
    metrics["total_tokens"] = None
    if (lead.get("total_tokens_complete") is True and lead.get("total_tokens") is not None
            and all(entry.get("total_tokens_complete") is True for entry in usage.values())):
        metrics["total_tokens"] = lead["total_tokens"] + sum(entry["total_tokens"] for entry in usage.values())
    costs = [part["estimated_cost_usd"] for part in (lead, *usage.values())
             if isinstance(part, dict) and part.get("estimated_cost_usd") is not None]
    if costs:
        metrics["estimated_cost_usd"] = round(sum(costs), 6)
    durations = [entry["duration_ms"] for entry in usage.values() if entry.get("duration_ms") is not None]
    if durations:
        execution = sum(durations)
        metrics["worker_execution_ms"] = execution
        if context.get("worker_active_ms") is not None:
            active = min(context["worker_active_ms"], wall)
            metrics["estimated_serial_time_ms"] = wall - active + execution
    return metrics


def _phase(parent: dict, phase_id: str) -> dict:
    _safe(phase_id, ID_RE, "phase id")
    for phase in parent["phases"]:
        if phase["id"] == phase_id:
            return phase
    phase = {"id": phase_id, "status": "not_started", "route": None,
             "blocker_code": None, "workers": [], "child_run_ids": []}
    parent["phases"].append(phase)
    return phase


def link_publication_child(run_id: str, phase_id: str, child_id: str, *, repo_root: Path = ROOT) -> None:
    """Link the publication run the trusted adapter started for this parent; idempotent.

    The adapter runs as a subprocess of the lead and holds no lease, so, like
    step records, this write takes the run lock only. It can add nothing but a
    child id to an existing phase, and only for a child whose own record names
    this parent, so the link does not depend on the lead recording a child event.
    """
    child_id = _safe(child_id, ID_RE, "child run id")
    with _run_lock(repo_root, run_id):
        record = provenance.get_run(repo_root, run_id)
        if record["outcome"] != "in_progress":
            raise ParentRunError("parent run is terminal")
        parent = _parent(record)
        phase = next((p for p in parent["phases"] if p["id"] == phase_id), None)
        if phase is None or child_id == run_id:
            raise ParentRunError("unknown phase or self link")
        child = provenance.get_run(repo_root, child_id)
        receipt = (child.get("github_integration") or {}).get("publication_receipt") or {}
        if receipt.get("parent_run_id") != run_id:
            raise ParentRunError("child run does not publish for this parent")
        if child_id not in phase.setdefault("child_run_ids", []):
            phase["child_run_ids"].append(child_id)
            provenance.update_parent_orchestration(repo_root, run_id, parent)


def record_event(run_id: str, event: dict, *, owner_id: str | None = None, repo_root: Path = ROOT) -> dict:
    with _owned(run_id, owner_id, repo_root):
        return _record_event_unlocked(run_id, event, repo_root=repo_root)


def _repair_round(parent: dict, event: dict) -> None:
    """Reopen only the producer and its reviews. Activity and usage survive the reset."""
    phase = _phase(parent, event["phase"])
    revision = event["revision"]
    if (parent.get("execution_profile") != "trio" or phase["status"] != "in_progress"
            or not phase.get("workspace_bound") or not phase.get("route")
            or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision)
            or _missing_reviews([phase], "trio")):
        raise ParentRunError("repair needs a bound, reviewed implementation", error_code="REPAIR_NOT_READY")
    used = phase.get("repairs_used", 0)
    if used >= parent.get("repair_limit", 0):
        raise ParentRunError("in-place repair allowance exhausted", error_code="REPAIRS_EXHAUSTED")
    if phase.get("last_repair_revision") == revision:
        raise ParentRunError("the last repair left the candidate unchanged", error_code="REPAIR_NO_PROGRESS")
    epoch = len(phase.get("escalations") or [])
    for worker in phase["workers"]:
        if worker.get("route_epoch", 0) == epoch and worker["step_id"] != "codex_specifier":
            worker.update(status="not_started", blocker_code=None)
            worker.pop("auto_recorded", None)
    phase.pop("reviewed_epoch", None)
    phase.update(repairs_used=used + 1, last_repair_revision=revision)


def _record_event_unlocked(run_id: str, event: dict, *, repo_root: Path = ROOT) -> dict:
    if not isinstance(event, dict) or not isinstance(event.get("kind"), str):
        raise ParentRunError("event must have a kind")
    kind = event["kind"]
    allowed = {
        "phase": {"kind", "phase", "status", "route", "routing", "policy_version", "blocker_code", "escalation_reason",
                  "route_task_result"},
        "repair_round": {"kind", "phase", "revision"},
        "escalation": {"kind", "phase", "from_route", "to_route", "reason"},
        "worker": {"kind", "phase", "step_id", "only_if_open", "model", "backend", "backend_model", "reasoning_effort", "status", "blocker_code", "installed_backend_version", "required_backend_version"},
        "child": {"kind", "phase", "run_id"},
        "mutation": {"kind", "github", "code"},
        "context": {"kind", "starting_commit", "baseline_tokens", "context_tokens", "working_tokens", "compaction"},
        "usage": {"kind", "backend", "estimated_cost_usd", *USAGE_COUNTERS},
        "wave": {"kind", "wave_id", "task_ids", "status", "integration_path"},
        "concurrency": {"kind", "peak_workers", "active_ms"},
        "spawn": {"kind"},
        "activity": {"kind", "status", "tool", "task_id", "step_id", "subagent_id", "route", "prompt_digest",
                     "prompt_excerpt", "goal", "result_summary", "result_digest", "commit_sha"},
        "interaction": {"kind", "type", "summary", "task_id", "step_id", "subagent_id", "reply_to"},
        "lead_usage": {"kind", "model", "phase", "task_type", "turn_index", "duration_ms", "input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "total_tokens", "estimated_cost_usd"},
        "checkpoint": {"kind", "phase", "reason", "workspace_bound"},
        "lead_limit": {"kind", "state", "max_lead_calls", "source", "warn_at", "calls"},
        "lead_call_warning": {"kind", "calls"},
        "lead_call_limit_reached": {"kind", "calls"},
        "failure": {"kind", "phase", "step_id", "code", "head", "inputs_digest", "blocker_kind"},
        "retry_gate": {"kind", "phase", "step_id", "head", "inputs_digest", "retry_budget", "source"},
        "worker_sandbox": {"kind", "state", "source", "allowed_domains", "cache_directories", "policy_source",
                           "policy_commit", "local_drift", "user_settings_widening"},
        "diff_floors": {"kind", "phase", "status", "from_route", "to_route", "capacity_raised", "matches", "head",
                        "route_task_result", "paths", "operation", "base", "wave_id", "path_digests"},
        "scope_check": {"kind", *SCOPE_FIELDS},
    }
    required = {
        "phase": {"kind", "phase", "status"},
        "repair_round": {"kind", "phase", "revision"},
        "escalation": {"kind", "phase", "from_route", "to_route", "reason"},
        "worker": {"kind", "phase", "step_id", "status"},
        "child": {"kind", "phase", "run_id"},
        "mutation": {"kind"},
        "context": {"kind"},
        "usage": {"kind", "backend"},
        "wave": {"kind", "wave_id", "task_ids", "status"},
        "concurrency": {"kind", "peak_workers", "active_ms"},
        "spawn": {"kind"},
        "activity": {"kind", "status", "tool"},
        "interaction": {"kind", "type", "summary", "task_id", "step_id"},
        "lead_usage": {"kind", "model"},
        "checkpoint": {"kind", "phase", "reason"},
        "lead_limit": {"kind", "state"},
        "lead_call_warning": {"kind"},
        "lead_call_limit_reached": {"kind"},
        "failure": {"kind", "phase", "step_id", "code"},
        "retry_gate": {"kind", "phase", "step_id", "retry_budget", "source"},
        "worker_sandbox": {"kind", "state", "source"},
        "diff_floors": {"kind", "phase", "status", "matches"},
        "scope_check": {"kind", "stage", "verdict", "latched"},
    }
    if kind not in allowed or set(event) - allowed[kind]:
        raise ParentRunError("unsupported event or unexpected fields")
    if not required[kind] <= set(event) or (kind == "mutation" and not {"github", "code"} & set(event)):
        raise ParentRunError("event is missing required fields", error_code="PARENT_EVENT_FIELDS_INVALID")
    record = provenance.get_run(repo_root, run_id)
    if record["outcome"] != "in_progress":
        raise ParentRunError("parent run is terminal")
    parent = _parent(record)
    if kind == "repair_round":
        _repair_round(parent, event)
    elif kind == "escalation":
        phase = _phase(parent, event["phase"])
        current = (phase.get("escalations") or [{}])[-1].get("to_route") or phase["route"]
        if (phase["status"] in {"completed", "blocked", "failed", "partial"}
                or event["from_route"] != current
                or event["to_route"] not in ESCALATION_TARGETS.get(current, set())
                or event["reason"] not in ESCALATION_REASONS):
            raise ParentRunError("invalid phase route escalation", error_code="PARENT_ESCALATION_INVALID")
        if any(worker["status"] == "in_progress" for worker in phase["workers"]):
            raise ParentRunError("phase workers are still in progress", error_code="PARENT_ESCALATION_WORKERS_IN_FLIGHT")
        _escalation_capacity(phase)
        phase.setdefault("escalations", []).append({"from_route": current,
            "to_route": event["to_route"], "reason": event["reason"],
            "at": datetime.now(timezone.utc).isoformat(), "confirmed": False})
    elif kind == "phase":
        phase = _phase(parent, event["phase"])
        status = event.get("status")
        if status not in PHASE_STATUSES:
            raise ParentRunError("invalid phase status", error_code="PARENT_PHASE_STATUS_INVALID")
        if parent.get("execution_profile") == "trio":
            if status == "completed" and (phase.get("reviewed_epoch") != len(phase.get("escalations") or [])
                                          or _missing_reviews([phase], "trio")):
                raise ParentRunError("complete the routed steps and record review_synthesis before closing the phase",
                                     error_code="PARENT_REVIEW_MISSING")
            if status == "in_progress" and "route" in event:
                phase.pop("reviewed_epoch", None)  # a new candidate always needs its own decision
        if status == "completed" and phase.get("workspace_bound"):
            raise ParentRunError("integrate the task's wave before completing its phase",
                                 error_code="PARENT_PHASE_INTEGRATION_REQUIRED")
        if phase["status"] in {"completed", "blocked", "failed", "partial"} and status != phase["status"]:
            raise ParentRunError("phase is already terminal", error_code="PARENT_PHASE_TRANSITION_INVALID")
        phase["status"] = status
        if "route" in event:
            if event["route"] not in ROUTES:
                raise ParentRunError("invalid route")
            current = (phase.get("escalations") or [{}])[-1].get("to_route") or phase["route"]
            if current is not None and current != event["route"]:
                raise ParentRunError("phase route conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
            if phase["route"] is None:
                phase["route"] = event["route"]
            elif phase.get("escalations"):
                latest = phase["escalations"][-1]
                if latest.get("reason") == PATH_FLOOR_REASON and not latest.get("confirmed"):
                    _confirm_path_floor_reroute(phase, latest, event)
                latest["confirmed"] = True
        if "routing" in event:
            if "route" not in event or not isinstance(event["routing"], dict):
                raise ParentRunError("routing metadata requires a selected route")
            routing = dict(event["routing"])
            if "path_floor_matches" in routing:
                # Bounded and secret-masked exactly like the post-diff check's matches.
                routing["path_floor_matches"] = _path_floor_matches(routing["path_floor_matches"])
            if phase.get("escalations"):
                latest = phase["escalations"][-1]
                if "routing" in latest and latest["routing"] != routing:
                    raise ParentRunError("escalation routing conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
                latest["routing"] = routing
            elif "routing" in phase and phase["routing"] != routing:
                raise ParentRunError("phase routing conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
            else:
                phase["routing"] = routing
        if "policy_version" in event:
            if type(event["policy_version"]) is not int or event["policy_version"] < 1:
                raise ParentRunError("invalid policy version")
            if parent["policy_version"] is not None and parent["policy_version"] != event["policy_version"]:
                raise ParentRunError("policy version conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
            parent["policy_version"] = event["policy_version"]
        if "blocker_code" in event:
            value = _safe(event["blocker_code"], CODE_RE, "blocker code")
            if phase["blocker_code"] is not None and phase["blocker_code"] != value:
                raise ParentRunError("phase blocker conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
            phase["blocker_code"] = value
        if "escalation_reason" in event:
            if event["escalation_reason"] not in ESCALATION_REASONS:
                raise ParentRunError("invalid escalation reason", error_code="PARENT_ESCALATION_REASON_INVALID")
            phase["escalation_reason"] = event["escalation_reason"]
        _checkpoint(parent, reason="phase_boundary", phase=phase["id"])
    elif kind == "worker":
        phase = _phase(parent, event["phase"])
        step_id = _safe(event.get("step_id"), ID_RE, "step id")
        if step_id is None or event.get("status") not in WORKER_STATUSES:
            raise ParentRunError("invalid worker event")
        epoch = len(phase.get("escalations") or [])
        worker = next((item for item in phase["workers"]
                       if item["step_id"] == step_id and item.get("route_epoch", 0) == epoch), None)
        if worker is None:
            if epoch > 0 and event["status"] in {"completed", "blocked", "failed"}:
                raise ParentRunError("escalated worker has no recorded start", error_code="PARENT_WORKER_TRANSITION_INVALID")
            worker = {"step_id": step_id, "model": None, "backend": None, "backend_model": None, "status": "not_started",
                      "route_epoch": epoch,
                      "blocker_code": None, "installed_backend_version": None,
                      "required_backend_version": None}
            phase["workers"].append(worker)
        prior = worker["status"]
        automatic = event.get("only_if_open") is True
        if (parent.get("execution_profile") == "trio" and not automatic
                and event["status"] == "completed" and prior != "completed"):
            raise ParentRunError("trio completions require a successful tool result",
                                 error_code="PARENT_WORKER_TRANSITION_INVALID")
        if worker.get("auto_recorded") and not automatic:
            # The lead restating a worker the extension already recorded (the old habit) is never an error.
            if prior in {"completed", "blocked", "failed"} and event["status"] in {"not_started", "in_progress"}:
                return parent  # a start after the automatic terminal status: nothing to change
            # The routed plan's reasoning effort is authoritative: a different value from the lead is a no-op.
            event = {key: value for key, value in event.items()
                     if not (key == "reasoning_effort" and worker.get("reasoning_effort") not in (None, value))}
        # Validate every field before anything can return or change, including the automatic no-op.
        if "only_if_open" in event and event["only_if_open"] is not True:
            raise ParentRunError("invalid worker event")
        if "reasoning_effort" in event and event["reasoning_effort"] not in REASONING_EFFORTS:
            raise ParentRunError("invalid reasoning effort")
        values = {key: _safe(event[key], pattern, key) for key, pattern in (
            ("model", MODEL_RE), ("backend", MODEL_RE), ("backend_model", MODEL_RE), ("blocker_code", CODE_RE),
            ("installed_backend_version", VERSION_RE), ("required_backend_version", VERSION_RE)) if key in event}
        retry_started, retry_succeeded = _retry_activity(parent, phase, step_id) if prior == "failed" else (False, False)
        if prior == "failed" and event["status"] == "in_progress" and retry_started:
            # The retry's own launch record: the failure stands (and stays visible) until the retry completes.
            return parent
        retried = prior == "failed" and event["status"] == "completed" and retry_succeeded
        if event.get("only_if_open") is True and prior not in {"not_started", "in_progress"} and not retried:
            # The lifecycle's automatic record of a worker's raw result: never overrides a recorded status.
            return parent
        terminal = {"completed", "blocked", "failed"}
        override = None
        if retried:
            # A later start of the same step after its failure: the retry's success replaces the failure. The
            # failure stays in `worker_overrides`, recorded by the lead or by the extension's automatic record.
            history = [item for item in parent.get("worker_overrides") or []
                       if (item["phase_id"], item["step_id"], item["route_epoch"]) == (phase["id"], step_id, epoch)]
            if (len(history) >= MAX_OVERRIDES_PER_WORKER
                    or len(parent.get("worker_overrides") or []) >= MAX_WORKER_OVERRIDES):
                raise ParentRunError("too many overrides recorded for this worker or run",
                                     error_code="PARENT_WORKER_OVERRIDE_LIMIT")
            override = {"phase_id": phase["id"], "step_id": step_id, "route_epoch": epoch,
                        "from_status": prior, "from_blocker_code": worker.get("blocker_code"),
                        "to_status": "completed", "blocker_code": None, "phase_status": phase["status"],
                        "by": "extension" if event.get("only_if_open") is True else "lead",
                        "reason": "retry_succeeded", "at": _now()}
            worker["blocker_code"] = None
            _clear_signatures(parent, phase["id"], step_id, epoch)  # the retry worked: its failures no longer count
        elif prior in terminal:
            # The lead's judgment wins over an earlier record, but never silently: each override is
            # appended to `worker_overrides` with what it replaced. Allowed: completed -> failed/blocked
            # and failed -> blocked (each with a blocker code), and a failed/blocked worker restated with
            # a different blocker code. Nothing else reopens or changes a terminal worker.
            reclassified = event["status"] != prior
            recoded = (not reclassified and prior in {"failed", "blocked"} and "blocker_code" in values
                       and values["blocker_code"] != worker.get("blocker_code"))
            if reclassified and not ((prior, event["status"]) in {("completed", "failed"), ("completed", "blocked"),
                                                                  ("failed", "blocked")}
                                     and values.get("blocker_code") is not None):
                raise ParentRunError("worker is already terminal", error_code="PARENT_WORKER_TRANSITION_INVALID")
            if reclassified or recoded:
                history = [item for item in parent.get("worker_overrides") or []
                           if (item["phase_id"], item["step_id"], item["route_epoch"]) == (phase["id"], step_id, epoch)]
                seen = {worker.get("blocker_code")} | {code for item in history
                                                       for code in (item["from_blocker_code"], item["blocker_code"])}
                if recoded and values["blocker_code"] in seen:
                    raise ParentRunError("worker was already recorded with this blocker code in this route epoch",
                                         error_code="PARENT_WORKER_RECODE_REPEATED")
                if (len(history) >= MAX_OVERRIDES_PER_WORKER
                        or len(parent.get("worker_overrides") or []) >= MAX_WORKER_OVERRIDES):
                    raise ParentRunError("too many overrides recorded for this worker or run",
                                         error_code="PARENT_WORKER_OVERRIDE_LIMIT")
                override = {"phase_id": phase["id"], "step_id": step_id, "route_epoch": epoch,
                            "from_status": prior, "from_blocker_code": worker.get("blocker_code")}
                details = {key: worker[key] for key in ("installed_backend_version", "required_backend_version")
                           if worker.get(key) is not None}
                if details:
                    override["from_details"] = details
                override.update(to_status=event["status"], blocker_code=values["blocker_code"],
                                phase_status=phase["status"], by="lead", at=_now())
        worker["status"] = event["status"]
        if "reasoning_effort" in event:
            if worker.get("reasoning_effort") is not None and worker["reasoning_effort"] != event["reasoning_effort"]:
                raise ParentRunError("worker field conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
            worker["reasoning_effort"] = event["reasoning_effort"]
        for key, value in values.items():
            replaced = key == "blocker_code" and override is not None
            # The same model with or without its provider prefix (`gpt-5.2-codex` vs `openai-codex/gpt-5.2-codex`).
            same_model = (key in {"model", "backend_model"} and worker.get(key) is not None
                          and str(value).rsplit("/", 1)[-1] == str(worker[key]).rsplit("/", 1)[-1])
            if worker.get(key) is not None and value != worker[key] and not replaced and not same_model:
                raise ParentRunError("worker field conflicts with prior event", error_code="PARENT_EVENT_CONFLICT")
            if not same_model:
                worker[key] = value
        if automatic:
            worker["auto_recorded"] = True
        if override is not None:
            parent.setdefault("worker_overrides", []).append(override)
    elif kind == "child":
        phase = _phase(parent, event["phase"])
        child_id = _safe(event.get("run_id"), ID_RE, "child run id")
        if child_id is None or child_id == run_id or not provenance.run_path(repo_root, child_id).exists():
            raise ParentRunError("child run does not exist or links to itself")
        if child_id not in phase["child_run_ids"]:
            phase["child_run_ids"].append(child_id)
    elif kind == "context":
        _context_event(parent, event)
    elif kind == "usage":
        _usage_event(parent, event)
    elif kind == "spawn":
        parent.setdefault("context", empty_context())["spawned_agents"] += 1
    elif kind == "activity":
        if event["status"] not in {"started", "finished", "failed", "spawned"} or event["tool"] not in {"spawn_subagent", "message_subagent", "ClaudeWorker", "AskClaude", "OpusReview", "GeminiReview"}:
            raise ParentRunError("invalid activity event")
        entry = {"at": datetime.now(timezone.utc).isoformat(), "status": event["status"], "tool": event["tool"]}
        for field in ("task_id", "step_id", "subagent_id"):
            entry[field] = _safe(event.get(field), ID_RE, field)
        # Optional, set by the lifecycle extension at worker start: the routed route and a SHA-256 digest of
        # the worker contract (the contract text itself is never recorded).
        if event.get("route") is not None:
            if event["route"] not in ROUTES:
                raise ParentRunError("invalid activity route")
            entry["route"] = event["route"]
        if event.get("prompt_digest") is not None:
            digest = event["prompt_digest"]
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ParentRunError("invalid activity prompt digest")
            entry["prompt_digest"] = digest
        # Bounded text, set by the extension from what it observes: the start of the worker contract and the
        # start of the worker's result. Sanitised here, never rejected: control characters are dropped,
        # whitespace is collapsed, and secret-like text is replaced by a marker. The full text lives only in
        # the Pi session transcript.
        for field, limit in (("prompt_excerpt", ACTIVITY_EXCERPT_CHARS), ("goal", ACTIVITY_GOAL_CHARS),
                             ("result_summary", ACTIVITY_SUMMARY_CHARS)):
            if event.get(field) is not None:
                if not isinstance(event[field], str):
                    raise ParentRunError(f"invalid activity {field}")
                entry[field] = _bounded_text(event[field], limit)
        if event.get("result_digest") is not None:
            if not isinstance(event["result_digest"], str) or not DIGEST_RE.fullmatch(event["result_digest"]):
                raise ParentRunError("invalid activity result digest")
            entry["result_digest"] = event["result_digest"]
        if event.get("commit_sha") is not None:
            if not isinstance(event["commit_sha"], str) or not COMMIT_RE.fullmatch(event["commit_sha"]):
                raise ParentRunError("invalid activity commit sha")
            entry["commit_sha"] = event["commit_sha"]
        parent.setdefault("activity", []).append(entry)
        parent["activity"] = parent["activity"][-500:]
    elif kind == "interaction":
        if event["type"] not in {"directive", "feedback", "decision"}:
            raise ParentRunError("invalid interaction type")
        summary = event["summary"]
        issues: list[str] = []
        provenance._validate_compact_text(summary, "interaction.summary", issues)
        if (not isinstance(summary, str) or not summary.strip() or len(summary) > 180
                or issues or summary != summary.strip()):
            raise ParentRunError("interaction summary must be concise, single-line, and non-secret")
        task_id = _safe(event["task_id"], ID_RE, "task id")
        step_id = _safe(event["step_id"], ID_RE, "step id")
        if task_id is None or step_id is None:
            raise ParentRunError("interaction requires task and step ids")
        subagent_id = _safe(event.get("subagent_id"), ID_RE, "subagent id")
        interactions = parent.setdefault("interactions", [])
        reply_to = event.get("reply_to")
        if reply_to is not None and (type(reply_to) is not int or reply_to < 1
                                     or not any(item["sequence"] == reply_to for item in interactions)):
            raise ParentRunError("interaction reply_to must name an earlier step")
        entry = {"sequence": (interactions[-1]["sequence"] + 1 if interactions else 1),
                 "at": datetime.now(timezone.utc).isoformat(), "type": event["type"],
                 "summary": summary, "task_id": task_id, "step_id": step_id,
                 "subagent_id": subagent_id, "reply_to": reply_to}
        if (parent.get("execution_profile") == "trio" and event["type"] == "decision"
                and step_id == "review_synthesis"):
            phase = _phase(parent, task_id)
            if (not phase.get("route") or phase["status"] != "in_progress"
                    or _missing_reviews([phase], "trio")):
                raise ParentRunError("wait for the routed workers before review_synthesis",
                                     error_code="PARENT_REVIEW_MISSING")
            phase["reviewed_epoch"] = len(phase.get("escalations") or [])
        interactions.append(entry)
        parent["interactions"] = interactions[-500:]
    elif kind == "lead_usage":
        context = parent.setdefault("context", empty_context())
        lead = context.setdefault("lead_usage", {})
        _track_partial_counts(lead, event, bool(context.get("lead_calls")))
        if "total_tokens_complete" not in lead:
            lead["total_tokens_complete"] = True
        if event.get("total_tokens") is None:
            lead["total_tokens_complete"] = False
        model = _safe(event["model"], MODEL_RE, "lead model")
        if model is None:
            raise ParentRunError("lead model is required")
        if lead.get("model") not in (None, model):
            # Model changes are observable; the run-level field only names a
            # single lead model when one model served the whole run.
            lead["model"] = None
            lead["mixed_models"] = True
        elif not lead.get("mixed_models"):
            lead["model"] = model
        for field in ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "total_tokens"):
            if event.get(field) is not None:
                lead[field] = (lead.get(field) or 0) + _count(event[field], field)
        cost = event.get("estimated_cost_usd")
        lead["cost_complete"] = lead.get("cost_complete", True) and _event_priced(event, cost)
        if cost is not None:
            # Pi's own per-message list-price estimate for the lead; absent when unreported.
            if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
                raise ParentRunError("invalid estimated cost")
            lead["estimated_cost_usd"] = round(lead.get("estimated_cost_usd", 0) + cost, 6)
        phase = event.get("phase")
        if phase is not None:
            _safe(phase, ID_RE, "phase id")
        task_type = event.get("task_type")
        if task_type is not None:
            if task_type not in TASK_TYPES:
                raise ParentRunError("invalid task type")
        call = {"sequence": len(context.setdefault("lead_calls", [])) + 1,
                "phase": phase, "task_type": task_type, "model": model,
                "turn_index": None if event.get("turn_index") is None else _count(event["turn_index"], "turn index"),
                "duration_ms": None if event.get("duration_ms") is None else _count(event["duration_ms"], "duration ms")}
        for field in ("input_tokens", "output_tokens", "cached_tokens", "total_tokens"):
            call[field] = event.get(field)
        context["lead_calls"].append(call)
    elif kind in {"lead_limit", "lead_call_warning", "lead_call_limit_reached"}:
        _lead_limit_event(parent, event)
    elif kind == "failure":
        _failure_event(parent, event)
    elif kind == "worker_sandbox":
        effective = _worker_sandbox_event(parent, event)
        provenance.update_parent_orchestration(repo_root, run_id, parent)
        return {**parent, "worker_sandbox_effective": effective}
    elif kind == "diff_floors":
        _diff_floors_event(parent, event)
    elif kind == "scope_check":
        _scope_check_event(parent, event)
    elif kind == "retry_gate":
        gate = _retry_gate_event(parent, event)
        provenance.update_parent_orchestration(repo_root, run_id, parent)
        return {**parent, "retry_gate": gate}
    elif kind == "wave":
        if event["status"] == "integrating" and (blocker := parent.get("delivery", {}).get("local_blocker")):
            raise ParentRunError("target policy prevents local integration", error_code=blocker)
        _wave_event(parent, event)
        if event["status"] == "integrating":
            # Before integration mutates the parent checkout: a crash mid-integration is then drift.
            _checkpoint(parent, reason="integration_started")
        elif event["status"] == "integrated":
            _checkpoint(parent, reason="wave_integrated")
    elif kind == "checkpoint":
        if event["reason"] not in CHECKPOINT_EVENT_REASONS:
            raise ParentRunError("invalid checkpoint reason")
        if "workspace_bound" in event and event["workspace_bound"] is not True:
            raise ParentRunError("invalid checkpoint event")
        if event.get("workspace_bound") is True:
            if blocker := parent.get("delivery", {}).get("local_blocker"):
                raise ParentRunError("target policy prevents local worktree binding", error_code=blocker)
            # A bound worktree is the evidence that a mutating step may have run for this task and route epoch.
            # `bound_epochs` keeps every epoch that bound one (an escalation never forgets the old route's
            # worktree); `workspace_bound` stays true until an integrated wave covers the task.
            bound = _phase(parent, event["phase"])
            epoch = len(bound.get("escalations") or [])
            if epoch not in bound.setdefault("bound_epochs", []):
                bound["bound_epochs"].append(epoch)
            bound["workspace_bound"] = True
        _checkpoint(parent, reason=event["reason"], phase=_safe(event["phase"], ID_RE, "phase id"))
    elif kind == "concurrency":
        context = parent.setdefault("context", empty_context())
        peak = _count(event["peak_workers"], "peak workers")
        context["peak_concurrent_workers"] = max(peak, context.get("peak_concurrent_workers") or 0)
        context["worker_active_ms"] = (context.get("worker_active_ms") or 0) + _count(event["active_ms"], "active ms")
        provenance.update_parent_orchestration(repo_root, run_id, parent,
                                               orchestration_metrics=delegation_metrics(record, parent))
        return parent
    else:
        for key in ("github", "code"):
            if key in event:
                value = event[key]
                if type(value) is not int or value < 0:
                    raise ParentRunError("invalid mutation count")
                parent["mutations"][key] = value
        _checkpoint(parent, reason="mutation_recorded")
    if kind in {"worker", "usage", "spawn", "lead_usage"}:
        provenance.update_parent_orchestration(repo_root, run_id, parent,
                                               orchestration_metrics=delegation_metrics(record, parent))
    else:
        provenance.update_parent_orchestration(repo_root, run_id, parent)
    return parent


def finish(run_id: str, status: str, *, blocker_code: str | None = None, owner_id: str | None = None,
           repo_root: Path = ROOT, lead_stop: dict | None = None) -> dict:
    """Finalize the run as its owner; the explicit outcome releases that owner's lease."""
    with _owned(run_id, owner_id, repo_root) as held:
        record = _finish_unlocked(run_id, status, blocker_code=blocker_code, repo_root=repo_root,
                                  lead_stop=lead_stop)
        if record.get("outcome") != "in_progress" and held.lease is not None:
            held.release()
    return record


def _finish_unlocked(run_id: str, status: str, *, blocker_code: str | None = None,
                     repo_root: Path = ROOT, lead_stop: dict | None = None) -> dict:
    if status not in STATUSES:
        raise ParentRunError("invalid final status")
    record = provenance.get_run(repo_root, run_id)
    parent = _parent(record)
    if record["outcome"] != "in_progress":
        return record
    if status == "COMPLETED":
        latched = scope_latch(parent)
        if latched:
            raise ParentRunError("a worker call's parent-checkout check " +
                                 ("found the checkout changed" if latched == "WORKER_SCOPE_VIOLATION"
                                  else "could not verify the checkout") + "; finish PARTIAL or BLOCKED",
                                 error_code=latched)
        phases = parent["phases"]
        unconfirmed = [phase["id"] for phase in phases if phase.get("escalations")
                       and not phase["escalations"][-1].get("confirmed")]
        if unconfirmed:
            raise ParentRunError("escalated phases still require a confirmed route: " + ", ".join(unconfirmed[:12]),
                                 error_code="PARENT_ROUTE_RECHECK_REQUIRED")
        open_states = {"not_started", "in_progress"}
        unfinished = [f"phase {phase['id']} is {phase['status']}" for phase in phases if phase["status"] in open_states]
        unfinished += [f"worker {phase['id']}/{worker['step_id']} is {worker['status']}"
                       for phase in phases for worker in phase["workers"]
                       if worker["status"] in open_states
                       and worker.get("route_epoch", 0) == len(phase.get("escalations") or [])]
        if unfinished:
            # Named so the lead can record each one and finish again in a single step.
            raise ParentRunError("unfinished: " + "; ".join(unfinished[:12]) +
                                 ". Record each as completed, blocked or failed, then finish again",
                                 error_code="PARENT_COMPLETION_INCOMPLETE")
        # An integration begun and never ended leaves the parent checkout in an unknown state. A wave that was
        # only declared (read-only work, nothing to merge) stays as recorded.
        integrating = [wave["id"] for wave in parent.get("waves") or []
                       if wave["status"] == "integrating" and _wave_is_current(phases, wave)]
        if integrating:
            raise ParentRunError("wave integration was begun and never ended: " + ", ".join(integrating[:12]) +
                                 ". Record integrate_end, or finish as PARTIAL",
                                 error_code="PARENT_WAVE_INTEGRATING")
        # Checked per task, not per wave: a refused implicit-wave write leaves a bound task with no wave at all,
        # and an escalation keeps the old route's worktree (`bound_epochs`) until an integrated wave covers it.
        unmerged = [f"{phase['id']} (route epochs {phase.get('bound_epochs') or [0]})"
                    for phase in phases if phase.get("workspace_bound")]
        if unmerged:
            raise ParentRunError("task with a bound worktree was never integrated: " + ", ".join(unmerged[:12]) +
                                 ". Declare a wave for it and record integrate_begin and integrate_end, "
                                 "or finish as PARTIAL",
                                 error_code="PARENT_WAVE_NOT_INTEGRATED")
        if parent.get("execution_profile") == "trio" and not any(
                phase["route"] and phase["status"] == "completed" for phase in phases):
            raise ParentRunError("no completed trio task", error_code="PARENT_REVIEW_MISSING")
        missing = _missing_reviews(phases, parent.get("execution_profile"))
        if missing:
            raise ParentRunError("mandatory independent review not completed for phase " + ", ".join(missing[:12]) +
                                 ". Run and record the review, or finish as PARTIAL",
                                 error_code="PARENT_REVIEW_MISSING")
        delivery = parent.get("delivery")
        integrated = sum(w["status"] == "integrated" for w in parent.get("waves") or [])
        if delivery and integrated and delivery["mode"] == "local":
            delivery.update(state="local", waves=integrated)
        elif delivery and integrated:
            goal = "merged" if delivery["mode"] == "merge" else "draft"
            if delivery["state"] != goal or delivery.get("waves") != integrated:
                raise ParentRunError("call orchestration_record deliver on the integrated branch before completion",
                                     error_code="DELIVERY_REQUIRED")
    else:
        _reconcile_open(parent, status)
    parent["final_status"] = status
    parent["blocker_code"] = _safe(blocker_code, CODE_RE, "blocker code")
    if lead_stop is not None:
        parent["lead_stop"] = lead_stop
    return provenance.finish_run(repo_root, run_id, outcome=status.lower(),
                                 parent_orchestration=parent,
                                 orchestration_metrics=delegation_metrics(record, parent))


def _wave_is_current(phases: list[dict], wave: dict) -> bool:
    """A wave no later wave has superseded: some task of it still names it as its wave."""
    return any(phase.get("wave_id") == wave["id"] for phase in phases if phase["id"] in wave["task_ids"])


def _reconcile_open(parent: dict, status: str) -> None:
    """A run that ends without COMPLETED leaves no phase or worker open.

    Each phase, and each worker of the phase's current route epoch, still not_started or in_progress becomes `abandoned`, and the
    transition is appended to `parent.reconciled` with its prior status. Events, activity
    and every other field stay as recorded. A reconciled item is no longer open, so a
    repeated call adds nothing.
    """
    open_states = {"not_started", "in_progress"}
    at = _now()
    reason = f"run finished {status}"
    entries = parent.setdefault("reconciled", [])
    for phase in parent["phases"]:
        epoch = len(phase.get("escalations") or [])
        if phase["status"] in open_states:
            entries.append({"kind": "phase", "phase_id": phase["id"], "from_status": phase["status"],
                            "to": RECONCILED_STATUS, "reason": reason, "at": at})
            phase["status"] = RECONCILED_STATUS
        for worker in phase["workers"]:
            # Workers of an earlier route epoch were superseded by an escalation; like the COMPLETED
            # check, they are left exactly as recorded.
            if worker["status"] in open_states and worker.get("route_epoch", 0) == epoch:
                entries.append({"kind": "worker", "phase_id": phase["id"], "step_id": worker["step_id"],
                                "route_epoch": epoch, "from_status": worker["status"],
                                "to": RECONCILED_STATUS, "reason": reason, "at": at})
                worker["status"] = RECONCILED_STATUS
    for wave in parent.get("waves") or []:
        if wave["status"] in WAVE_OPEN_STATUSES:
            entries.append({"kind": "wave", "wave_id": wave["id"], "from_status": wave["status"],
                            "to": RECONCILED_STATUS, "reason": reason, "at": at})
            wave["status"] = RECONCILED_STATUS
    if not entries:
        del parent["reconciled"]


# Why the lead process stopped, as classified by the lifecycle extension from the lead model's final error.
# Only the cause and the provider's reset time are kept, never the provider's text.
LEAD_STOP_CODES = {"model_quota": "MODEL_QUOTA_EXHAUSTED"}
RETRY_AFTER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def settle(run_id: str, *, owner_id: str | None = None, repo_root: Path = ROOT,
           stop_cause: str | None = None, retry_after: str | None = None) -> dict:
    """Fail closed when the agent exits without recording an explicit outcome.

    A blocker a phase recorded wins. Otherwise a classified lead stop (a quota or rate-limit error of the
    lead model) gives its own code, and anything else stays ORCHESTRATION_OUTCOME_UNRECORDED. An unknown
    cause or a malformed reset time is dropped, never allowed to keep the run open.
    """
    record = provenance.get_run(repo_root, run_id)
    if record["outcome"] != "in_progress":
        return record
    phases = _parent(record)["phases"]
    observed = next((phase["blocker_code"] for phase in reversed(phases)
                     if phase["status"] == "blocked" and phase["blocker_code"]), None)
    stop_code = LEAD_STOP_CODES.get(stop_cause) if isinstance(stop_cause, str) else None
    lead_stop = None
    if observed is None and stop_code is not None:
        valid = isinstance(retry_after, str) and RETRY_AFTER_RE.fullmatch(retry_after)
        lead_stop = {"cause": stop_cause, "retry_after": retry_after if valid else None}
    return finish(run_id, "BLOCKED", blocker_code=observed or stop_code or "ORCHESTRATION_OUTCOME_UNRECORDED",
                  owner_id=owner_id, repo_root=repo_root, lead_stop=lead_stop)


def terminal_response(record: dict, *, repo_root: Path = ROOT) -> dict:
    """Add the actual trace location to the CLI result without changing the stored record."""
    return {**record, "trace_path": str(provenance.run_path(repo_root, record["run_id"]))}


class ParentRun:
    """In-process orchestration scope: all exceptions finalize the parent."""
    def __init__(self, *, worktree: Path, explicit_repo: str | None = None, repo_root: Path = ROOT):
        self.repo_root = repo_root
        # The in-process scope owns its run and holds the lease as this process.
        self.owner_id = f"inproc-{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self.run_id = start(worktree=worktree, explicit_repo=explicit_repo, repo_root=repo_root,
                            owner_id=self.owner_id, pid=os.getpid())["run_id"]

    def __enter__(self) -> "ParentRun":
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        record = provenance.get_run(self.repo_root, self.run_id)
        if record["outcome"] == "in_progress":
            if isinstance(exc, ParentRunBlocked):
                finish(self.run_id, "BLOCKED", blocker_code=exc.code, owner_id=self.owner_id, repo_root=self.repo_root)
            elif exc_type is not None:
                finish(self.run_id, "FAILED", blocker_code="ORCHESTRATION_EXECUTION_FAILED",
                       owner_id=self.owner_id, repo_root=self.repo_root)
            else:
                settle(self.run_id, owner_id=self.owner_id, repo_root=self.repo_root)
        return False

    def event(self, event: dict) -> dict:
        return record_event(self.run_id, event, owner_id=self.owner_id, repo_root=self.repo_root)

    def finish(self, status: str, blocker_code: str | None = None) -> dict:
        return finish(self.run_id, status, blocker_code=blocker_code, owner_id=self.owner_id,
                      repo_root=self.repo_root)

    def prepare_implementation(self, route: dict, preflight: Callable[[dict], dict],
                               create_worktree: Callable[[], Any]) -> Any:
        """The sole worktree transition in this API, gated by route preflight."""
        result = preflight(route)
        if not result.get("ok"):
            raise ParentRunBlocked(result.get("blocker_code", "MODEL_BACKEND_UNAVAILABLE"))
        return create_worktree()


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p_start = sub.add_parser("start")
    p_start.add_argument("--worktree", type=Path, required=True)
    p_start.add_argument("--repo")
    p_start.add_argument("--delivery", choices=("local", "draft", "merge"))
    p_start.add_argument("--owner", required=True, help="recorded owner; takes the run lease")
    p_start.add_argument("--pid", type=int, help="lease owner process (default: the caller)")
    p_resume = sub.add_parser("resume")
    p_resume.add_argument("run_id")
    p_resume.add_argument("--worktree", type=Path, required=True)
    p_resume.add_argument("--repo")
    p_resume.add_argument("--owner", required=True)
    p_resume.add_argument("--pid", type=int, help="lease owner process (default: the caller)")
    p_resume.add_argument("--handoff", action="store_true",
                          help="take this owner's lease from the launcher process that started the caller")
    p_event = sub.add_parser("event")
    p_event.add_argument("run_id")
    p_event.add_argument("--owner", required=True)
    p_finish = sub.add_parser("finish")
    p_finish.add_argument("run_id")
    p_finish.add_argument("status", choices=sorted(STATUSES))
    p_finish.add_argument("--blocker-code")
    p_finish.add_argument("--owner", required=True)
    p_settle = sub.add_parser("settle")
    p_settle.add_argument("run_id")
    p_settle.add_argument("--owner", required=True)
    p_settle.add_argument("--stop-cause", choices=sorted(LEAD_STOP_CODES))
    p_settle.add_argument("--retry-after")
    p_status = sub.add_parser("status")
    p_status.add_argument("run_id")
    p_status.add_argument("--worktree", type=Path)
    p_status.add_argument("--repo")
    args = parser.parse_args()
    event_kind = None
    try:
        if args.command == "start":
            result = start(worktree=args.worktree, explicit_repo=args.repo, owner_id=args.owner, delivery=args.delivery,
                           pid=args.pid if args.pid is not None else os.getppid())
        elif args.command == "resume":
            result = resume(args.run_id, worktree=args.worktree, owner_id=args.owner, explicit_repo=args.repo,
                            pid=args.pid if args.pid is not None else os.getppid(), handoff=args.handoff,
                            caller_pid=os.getppid())
        elif args.command == "event":
            payload = json.load(sys.stdin)
            event_kind = payload.get("kind") if isinstance(payload, dict) else None
            result = record_event(args.run_id, payload, owner_id=args.owner)
        elif args.command == "finish":
            result = terminal_response(finish(args.run_id, args.status, blocker_code=args.blocker_code,
                                              owner_id=args.owner))
        elif args.command == "status":
            result = status(args.run_id, worktree=args.worktree, explicit_repo=args.repo)
        else:
            result = terminal_response(settle(args.run_id, owner_id=args.owner, stop_cause=args.stop_cause,
                                              retry_after=args.retry_after))
        print(json.dumps(result, sort_keys=True))
        return 0
    except run_lease.LeaseError as exc:
        print(json.dumps({"ok": False, "component": "parent_orchestration", "operation": args.command,
                          "error_category": "LeaseError", **exc.payload(),
                          "run_id": getattr(args, "run_id", None)}, sort_keys=True))
        return 1
    except (ParentRunError, provenance.ProvenanceError, ValueError, json.JSONDecodeError,
            OSError) as exc:
        detail = str(exc) if isinstance(exc, ParentRunError) else None
        run_id = getattr(args, "run_id", None)
        if not isinstance(run_id, str) or not provenance.RUN_ID_PATTERN.fullmatch(run_id):
            run_id = None
        lifecycle_state = None
        if run_id is not None:
            try:
                lifecycle_state = provenance.get_run(ROOT, run_id)["parent_orchestration"]["final_status"]
            except (OSError, KeyError, TypeError, provenance.ProvenanceError):
                pass
        try:
            commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                                    capture_output=True, text=True, timeout=5)
            revision = commit.stdout.strip() if commit.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            revision = None
        error_code = (exc.error_code if isinstance(exc, ParentRunError)
                      else "PARENT_SCHEMA_INVALID" if isinstance(exc, provenance.RunSchemaValidationError)
                      else "PARENT_STORAGE_UNAVAILABLE")
        validation_path = None
        if isinstance(exc, provenance.RunSchemaValidationError) and exc.issues:
            candidate = exc.issues[0].split(":", 1)[0]
            if re.fullmatch(r"[A-Za-z0-9_./<>-]{1,160}", candidate):
                validation_path = candidate
        print(json.dumps({"ok": False, "component": "parent_orchestration",
                          "operation": args.command, "error_category": type(exc).__name__,
                          "error_code": error_code, "error": detail, "run_id": run_id,
                          "event_kind": event_kind if isinstance(event_kind, str) and
                            event_kind in {"phase", "worker", "child", "mutation", "context", "usage", "wave", "concurrency", "failure", "retry_gate", "scope_check"} else None,
                          "lifecycle_state": lifecycle_state, "validation_path": validation_path,
                          "orchestrator_commit": revision, "orchestrator_root": str(ROOT),
                          "resource_path": str(ROOT / ("schemas/run-record.schema.json" if
                            error_code in {"PARENT_SCHEMA_INVALID", "PARENT_STORAGE_UNAVAILABLE"}
                            else "tools/parent_orchestration.py")),
                          **({"details": exc.details} if isinstance(exc, ParentRunError) and exc.details else {})}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
