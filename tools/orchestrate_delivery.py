"""One durable delivery step for an interactive, owned /orchestrate run.

Pi calls this again while CI or human review is pending. No issue, queue, API key
or second planner is required. Only the original parent may advance its receipt.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import audit_backends
import delivery_autopilot as gate
import delivery_batch as batch
import delivery_observer
import github_integration as publication
import github_sync
import issue_dispatcher
import parent_orchestration as parent
import provenance

ROOT = Path(__file__).resolve().parents[1]
MODES = ("local", "draft", "merge")


def _json(args):
    return issue_dispatcher.command(["gh", *args], env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"})


def _text(args):
    return issue_dispatcher.command_text(["gh", *args], env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"})


def _evidence(record):
    phases = record["phases"]
    waves = [w for w in record.get("waves", []) if w["status"] == "integrated"]
    tasks = {task for wave in waves for task in wave["task_ids"]}
    if (not tasks or any(p["status"] != "completed" or p.get("workspace_bound") for p in phases)
            or any(w["status"] == "integrating" for w in record.get("waves", []))
            or parent._missing_reviews(phases, record.get("execution_profile")) or parent.scope_latch(record)):
        raise gate.Blocked("DELIVERY_INTEGRATION_REQUIRED")
    risk, reviewed = "low", True
    for phase in phases:
        if phase["id"] not in tasks:
            continue
        epoch = len(phase.get("escalations") or [])
        decision = (phase.get("escalations") or [phase])[-1]
        routing = decision.get("routing") or {}
        level = routing.get("failure_cost")
        if level not in batch.RISK_ORDER:
            raise gate.Blocked("DELIVERY_RISK_UNKNOWN")
        risk = max(risk, level, key=batch.RISK_ORDER.index)
        if {"security_sensitive", "destructive_operation"} & set(routing.get("signals") or []):
            risk = "critical"
        observed = {w["step_id"] for w in phase["workers"]
                    if w.get("route_epoch", 0) == epoch and w.get("auto_recorded") and w["status"] == "completed"}
        assignments = routing.get("assignments") or []
        if not assignments or any(a["step_id"] not in observed for a in assignments):
            raise gate.Blocked("DELIVERY_WORKER_EVIDENCE_MISSING")
        if record.get("execution_profile") == "trio":
            if phase.get("reviewed_epoch") != epoch:
                raise gate.Blocked("DELIVERY_REVIEW_REQUIRED")
        elif not parent.required_review_steps(decision.get("to_route") or phase["route"]):
            reviewed = False
    return len(waves), risk, reviewed


def _check_ci(gh_json, repo, receipt, required):
    """Use the PR's current rollup. An empty, missing or skipped suite is never a pass."""
    view = gh_json(["pr", "view", str(receipt["pr"]), "--repo", repo, "--json",
                    "headRefOid,baseRefName,statusCheckRollup,mergeStateStatus"])
    if (not isinstance(view, dict) or view.get("headRefOid") != receipt["head"]
            or view.get("baseRefName") != receipt["base"]):
        raise gate.Blocked("PR_CHANGED")
    if view.get("mergeStateStatus") in ("BEHIND", "DIRTY"):
        return "repair", "BASE_CHANGED"
    rows = view.get("statusCheckRollup")
    if not isinstance(rows, list) or not rows or any(not isinstance(item, dict) for item in rows):
        return "waiting", "CI_MISSING"
    names = [row.get("name") or row.get("context") for row in rows
             if row.get("conclusion") not in ("NEUTRAL", "SKIPPED")]
    state, _ = delivery_observer.classify_checks(rows, list(required or names))
    if state == "failed" or (state == "unknown" and delivery_observer.classify_checks(rows, names)[0] == "failed"):
        return "repair", "CHECKS_FAILED"
    if state == "unknown":
        return "waiting", "CI_MISSING"
    if state != "passed" or any(
            (item.get("status") or "COMPLETED") != "COMPLETED"
            or (item.get("state") or item.get("conclusion")) not in ("SUCCESS", "NEUTRAL", "SKIPPED")
            for item in rows):
        return "waiting", "CI_PENDING"
    return "passed", "CI_PASSED"


def _audit(pr, repo, gh_text, request):
    """Supply an independent review when routing selected only an implementer."""
    diff = gate.fetch_diff(gh_text, repo, pr["number"], gate.DEFAULTS["max_diff_bytes"])
    criteria = request["criteria"]
    task = {"title": request["title"], "objective": request["summary"],
            "criteria": "\n".join(criteria), "criteria_items": criteria}
    session = audit_backends.prepare({"backend": audit_backends.CODEX, "auth": "subscription"})
    report, _ = gate.call_cli(session, gate.build_prompt(task, pr, diff, "Local integration complete. CI pending."))
    if report["verdict"] not in ("pass", "fail"):
        raise gate.Blocked("AUDIT_RESULT_INVALID")
    context = batch._audit_repair_context({"verdict": report["verdict"], "report": json.dumps(report)}, criteria,
                                          posted=False)
    return report["risk"], context


def _publish(root, run_id, path, repo, d, request, adapter, verify):
    body = request["summary"].strip() + f"\n\nPico run {run_id}"
    with tempfile.TemporaryDirectory(prefix="pico-delivery-") as directory:
        body_file = Path(directory) / "body.md"
        body_file.write_text(body, encoding="utf-8")
        args = dict(worktree=path, explicit_repo=repo, base=d["base"], head=d["branch"],
                    title=request["title"], body_file=body_file, parent_run_id=run_id,
                    provenance_root=root, adapter=adapter, direct=True)
        preview = publication.publish(**args)
        if not preview.get("plan_hash") or preview.get("blocker_code"):
            raise gate.Blocked(preview.get("blocker_code") or "PUBLICATION_PLAN_INVALID")
        verify()
        applied = publication.publish(**args, apply=True, expected_plan_hash=preview["plan_hash"])
    if applied["status"] != "COMPLETED" or not applied.get("parent_linked"):
        raise gate.Blocked(applied.get("blocker_code") or "PUBLICATION_RECEIPT_REQUIRED")
    return applied["pr"]


def advance(run_id, owner, request, *, root=ROOT, adapter=github_sync, gh_json=_json, gh_text=_text):
    """Advance the existing branch only. Replayed polls never create a second PR."""
    with parent._owned(run_id, owner, root):
        run = provenance.get_run(root, run_id)
        record = parent._parent(run)
        if (not owner or record.get("owner_id") != owner or not record.get("delivery")
                or run["outcome"] != "in_progress" or record["final_status"] != "IN_PROGRESS"):
            raise gate.Blocked("DELIVERY_NOT_AUTHORIZED")
    repo = record["target_repository"]
    d = dict(record["delivery"])
    if d.get("local_blocker"):
        raise gate.Blocked(d["local_blocker"])
    waves, risk, reviewed = _evidence(record)

    def verify(**changes):
        # Never hold the run lock across GitHub calls. Publication links its own
        # child run, and the extension renews the lease during long CI waits.
        with parent._owned(run_id, owner, root):
            current = parent._parent(provenance.get_run(root, run_id))
            if (current.get("delivery") != d or current["final_status"] != "IN_PROGRESS"
                    or current["target_repository"] != repo or _evidence(current) != (waves, risk, reviewed)):
                raise gate.Blocked("DELIVERY_STALE")
            if changes:
                d.update(changes)
                current["delivery"] = dict(d)
                provenance.update_parent_orchestration(root, run_id, current)

    def result(state, reason):
        return {"ok": state in ("local", "draft", "merged", "waiting"), "state": state,
                "reason": reason, "delivery": d, "repository": repo}

    def repair(reason):
        if d["repairs"] >= d["limit"]:
            return result("blocked", "REPAIRS_EXHAUSTED " + reason)
        verify(state="repair")
        return result("repair", reason)

    mode = request.get("mode", d["mode"])
    if mode not in MODES or MODES.index(mode) > MODES.index(d["mode"]):
        raise gate.Blocked("DELIVERY_SCOPE_EXCEEDED")
    if d["state"] == "awaiting" and mode == "local":
        verify(mode="local", state="local", waves=waves)
        return result("local", "LOCAL_ONLY")
    if d["mode"] == "local" or (d["state"] != "awaiting" and mode != d["mode"]):
        raise gate.Blocked("DELIVERY_SCOPE_CHANGED")
    criteria = request.get("criteria")
    if (not isinstance(criteria, list) or not criteria or not Path(request["path"]).is_absolute()
            or any(not isinstance(s, str) or not s.strip() or provenance._contains_secret_like_content(s)
                   for s in [request.get("title"), request.get("summary"), *criteria])):
        raise gate.Blocked("DELIVERY_METADATA_INVALID")
    path = Path(request["path"]).resolve(strict=True)
    if publication.resolve_target(path, repo) != repo or publication._git(path, "status", "--porcelain"):
        raise gate.Blocked("DELIVERY_REQUIRES_CLEAN_TARGET")
    branch = publication._git(path, "symbolic-ref", "--short", "HEAD")
    head = publication._git(path, "rev-parse", "HEAD")
    if not branch.startswith(f"pico/{run_id}/") or not re.fullmatch(r"pico/[A-Za-z0-9._/-]{1,190}", branch):
        raise gate.Blocked("DELIVERY_BRANCH_INVALID")
    if branch != d.get("branch", branch):
        raise gate.Blocked("DELIVERY_BRANCH_CHANGED")
    if d["state"] in ("merged", "draft"):
        if head != d["head"] or waves != d["waves"]:
            raise gate.Blocked("DELIVERY_ALREADY_FINISHED")
        return result(d["state"], "ALREADY_DELIVERED")

    def authority(merging=False):
        auth = publication.authority_policy(repo, adapter)
        policy = auth.get("policy") or {}
        if policy.get("profile") != "guarded" or auth["branch"] != d.get("base", auth["branch"]):
            raise gate.Blocked("DELIVERY_POLICY_REQUIRED")
        batch.require_permissions(auth, ("create_worktrees", "commit", "push_branch", "create_pr"))
        if merging:
            batch.require_permissions(auth, ("mark_pr_ready", "merge"), risk=d["risk"])
        return auth

    def live(expected, *, allow_merged=False):
        pr = gate.live_pr(gh_json, repo, d["pr"])
        gate.require_default_base(gh_json, pr, repo)
        if (pr["head"].get("ref") != branch or pr["head"]["sha"] != expected
                or pr["base"]["ref"] != d["base"] or not isinstance(pr.get("draft"), bool)):
            raise gate.Blocked("PR_CHANGED")
        if not (allow_merged and pr.get("merged_at")):
            gate.require_eligible(pr, repo, expected, allow_draft=True)
        return pr

    if d["state"] in ("awaiting", "repair"):
        auth = authority()
        changes = {}
        if d["state"] == "repair":
            live(d["head"])
            if waves <= d["waves"] or head == d["head"]:
                raise gate.Blocked("DELIVERY_FRESH_INTEGRATION_REQUIRED")
            if not publication._is_ancestor(path, d["head"], head):
                raise gate.Blocked("DELIVERY_HISTORY_CHANGED")
            changes.update(previous=d["head"], repairs=d["repairs"] + 1)
        elif publication._remote_head_commit(path, publication._publication_remote(path, repo), branch):
            raise gate.Blocked("DELIVERY_BRANCH_IN_USE")
        if not publication._is_ancestor(path, auth["commit"], head):
            return result("repair", "BASE_CHANGED")
        limit = auth["policy"]["limits"]["repair_attempts"]
        if d["repairs"] + int("previous" in changes) > min(d.get("limit", limit), limit):
            raise gate.Blocked("REPAIRS_EXHAUSTED")
        verify(mode=mode, state="publishing", branch=branch, head=head, base=auth["branch"],
               limit=min(d.get("limit", limit), limit), waves=waves, risk=risk, audit="pending", **changes)
    if head != d["head"] or d["waves"] != waves:
        raise gate.Blocked("DELIVERY_CANDIDATE_CHANGED")
    if d["state"] == "publishing":
        authority()
        number = _publish(root, run_id, path, repo, d, request, adapter, verify)
        if d.get("pr", number) != number:
            raise gate.Blocked("PR_CHANGED")
        verify(pr=number, state="waiting")

    pr = live(head, allow_merged=True)
    if pr.get("merged_at"):
        merged = pr.get("merge_commit_sha") or ""
        if not gate.SHA.fullmatch(merged):
            return result("waiting", "MERGE_RECEIPT_PENDING")
        verify(state="merged", merge_commit=merged)
        return result("merged", "MERGED")
    if mode == "draft":
        if not pr["draft"]:
            raise gate.Blocked("DRAFT_STATE_CHANGED")
        verify(state="draft")
        return result("draft", "DRAFT_PUBLISHED")
    if d["state"] == "merging":
        return result("waiting", "MERGE_RECEIPT_PENDING")

    if d.get("audit") == "pending":
        authority(True)
        paths = gate.changed_files(gh_json, repo, d["pr"], pr.get("changed_files"))
        if any(gate.protected_reason(p) for p in paths):
            return result("blocked", "PROTECTED_PATH")
        if reviewed:
            verify(audit="routed")
        else:
            audit_risk, problem = _audit(pr, repo, gh_text, request)
            if problem:
                return repair("AUDIT_FAILED " + problem)
            verify(audit="codex-cli", risk=max(d["risk"], audit_risk, key=batch.RISK_ORDER.index))
    if pr["draft"]:
        authority(True)
        verify()
        if live(head)["draft"]:
            gh_text(["pr", "ready", str(d["pr"]), "--repo", repo])
        return result("waiting", "PR_READY")

    auth = authority(True)
    required = auth["policy"]["permissions"]["merge"].get("required_checks", [])
    review = gate.fresh_review_state(gh_json, repo, d["pr"], head)
    if review == "changes_requested":
        return repair("CHANGES_REQUESTED")
    state, reason = _check_ci(gh_json, repo, d, required)
    if state == "repair":
        return repair(reason)
    if state == "waiting" or review not in ("not_requested", "approved"):
        return result("waiting", reason if state == "waiting" else "REVIEW_PENDING")
    try:
        gate.require_fresh_review(gh_json, live(head), repo, d["pr"], head)
        gate.require_merge_readiness(gh_json, repo, d["pr"], head, d["base"])
    except gate.MergePending:
        return result("waiting", "REVIEW_OR_BRANCH_RULES_PENDING")
    if authority(True)["blob"] != auth["blob"]:
        return result("waiting", "POLICY_CHANGED")
    settings = gh_json(["api", f"repos/{repo}"])
    strategy = next((flag for key, flag in (("allow_merge_commit", "--merge"), ("allow_squash_merge", "--squash"),
                                            ("allow_rebase_merge", "--rebase")) if settings.get(key) is True), None)
    if not strategy:
        raise gate.Blocked("MERGE_METHOD_UNAVAILABLE")
    final = live(head)
    if final["draft"] or final.get("requested_reviewers") or final.get("requested_teams"):
        return result("waiting", "REVIEW_PENDING")
    verify(state="merging")
    try:
        gh_text(["pr", "merge", str(d["pr"]), "--repo", repo, strategy, "--match-head-commit", head])
    except issue_dispatcher.DispatcherError as exc:
        # A lost response can conceal a successful merge. Reconcile without
        # resending the write, including on restart with a "merging" receipt.
        if not live(head, allow_merged=True).get("merged_at") and "timed out" not in str(exc):
            return result("blocked", "MERGE_UNCONFIRMED")
    return result("waiting", "MERGE_RECEIPT_PENDING")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--owner", required=True)
    args = parser.parse_args()
    try:
        result = advance(args.run_id, args.owner, json.load(sys.stdin))
    except (gate.Ineligible, gate.Blocked, batch.AuthorityDenied) as exc:
        result = {"ok": False, "state": "blocked", "reason": str(exc)[:240],
                  "retry": str(exc) in ("PUBLICATION_FAILED", "PUBLICATION_PUSH_FAILED")}
    except (github_sync.GithubSyncError, issue_dispatcher.DispatcherError, gate.AutopilotError) as exc:
        # Retry failed GitHub reads, never a failed model audit or an ambiguous merge.
        transient = not isinstance(exc, gate.AutopilotError) or isinstance(exc.__cause__, issue_dispatcher.DispatcherError)
        result = {"ok": False, "state": "blocked", "reason": type(exc).__name__, "retry": transient}
    except (publication.IntegrationError, parent.ParentRunError, audit_backends.Unavailable,
            provenance.ProvenanceError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        result = {"ok": False, "state": "blocked", "reason": getattr(exc, "code", None)
                  or getattr(exc, "error_code", None) or type(exc).__name__}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
