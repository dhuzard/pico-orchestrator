"""Direct delivery using the real parent, publication adapter and a disposable Git remote."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import orchestrate_delivery as delivery  # noqa: E402
import parent_orchestration as parent  # noqa: E402
import provenance  # noqa: E402

REPO = "example/target"
OWNER = "test-driver"


class Target:
    def __init__(self, tmp_path, monkeypatch, mode="merge", trio=True, policy="full"):
        self.root, self.path, self.remote = tmp_path, tmp_path / "work", tmp_path / "remote.git"
        self.path.mkdir()
        (self.root / "schemas").symlink_to(ROOT / "schemas", target_is_directory=True)
        monkeypatch.setenv(provenance.STATE_ENV, str(tmp_path / "records"))
        monkeypatch.delenv("PI_TARGET_REPOSITORY", raising=False)
        if trio:
            monkeypatch.setenv("PICO_PROFILE", "trio")
        else:
            monkeypatch.delenv("PICO_PROFILE", raising=False)
        self.trio = trio
        self.git("init", "-q", "-b", "main")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        # Translate just the network transports into local Git. Real ref, ancestry,
        # content checks, non-force pushes and parent run records still execute.
        real_run = subprocess.run

        def offline(argv, *args, **kwargs):
            if argv[0] == "git" and len(argv) > 3 and argv[3] in ("push", "ls-remote"):
                assert "origin" in argv and "--force" not in argv
                argv = [str(self.remote) if part == "origin" else part for part in argv]
            assert argv[0] != "gh"
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", offline)
        self.policy = yaml.safe_load((ROOT / ".pi/autonomy.yaml").read_text())
        self.policy["permissions"]["merge"]["required_checks"] = ["test"]
        if policy != "absent":
            path = self.path / ".pi/autonomy.yaml"
            path.parent.mkdir()
            if policy == "starter":
                self.policy = yaml.safe_load((ROOT / "templates/autonomy.yaml").read_text())
            if policy == "draft":
                self.policy["permissions"]["merge"]["enabled"] = False
            path.write_text(yaml.safe_dump(self.policy))
            self.git("add", ".pi/autonomy.yaml")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.run_id = parent.start(worktree=self.path, repo_root=self.root, owner_id=OWNER,
                                   pid=os.getpid(), delivery=mode)["run_id"]
        self.branch = f"pico/{self.run_id}/delivery"
        self.git("switch", "-qc", self.branch)
        self.writes, self.reviews, self.pr = [], [], None
        self.method = "--merge"
        self.decision, self.merge_state = "", "CLEAN"
        self.ci = [{"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.integrate()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.path), "-c", "user.name=Pico",
                                        "-c", "user.email=pico@example.org", *args], text=True).strip()

    def record(self):
        return provenance.get_run(self.root, self.run_id)["parent_orchestration"]

    def integrate(self):
        record = self.record()
        i = len(record["phases"]) + 1
        earlier = self.git("rev-parse", "HEAD")
        (self.path / "app.py").write_text(f"value = {i}\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "fix")
        self.head = self.git("rev-parse", "HEAD")
        phase = parent._phase(record, f"T{i}")
        steps = ["codex_worker"]
        if self.trio:
            steps += ["claude_reviewer", "gemini_reviewer"]
            phase["reviewed_epoch"] = 0
        phase.update(status="completed", route="CODEX", wave_id=f"W{i}", routing={
            "task_type": "bugfix", "ambiguity": 1, "failure_cost": "low", "semantic_correctness": "normal",
            "diagnosis_required": False, "implementation_scope": "small", "signals": [], "matches": [],
            "fallback_applied": False, "assignments": [
                {"step_id": step, "family": step.split("_")[0], "role": step.split("_")[1],
                 "capacity_tier": "high", "ambiguity_capacity": 6, "rule": None} for step in steps]},
            workers=[dict(step_id=step, status="completed", auto_recorded=True, model=None, blocker_code=None,
                          installed_backend_version=None, required_backend_version=None) for step in steps],
            diff_floor_checks=[dict(at="2026-01-01T10:00:00Z", route_epoch=0, route="CODEX", wave_id=f"W{i}",
                                    status="passed", matches=[], operation="parent", base=earlier, head=self.head,
                                    path_digests=[hashlib.sha256(b"app.py").hexdigest()])])
        record.setdefault("waves", []).append({"id": f"W{i}", "status": "integrated", "task_ids": [phase["id"]]})
        provenance.update_parent_orchestration(self.root, self.run_id, record)

    def default_branch(self, *, repo):
        assert repo == REPO
        return "main"

    def branch_head(self, branch, *, repo):
        assert branch == "main" and repo == REPO
        return self.base

    def policy_file_at(self, commit, *, repo):
        assert commit == self.base
        text = yaml.safe_dump(self.policy)
        return {"type": "file", "path": ".pi/autonomy.yaml", "sha": hashlib.sha1(text.encode()).hexdigest(), "text": text}

    def list_prs(self, **kwargs):
        return [self.pr] if self.pr else []

    def create_pr(self, title, body, *, base, head, repo, draft):
        assert draft and head == self.branch and base == "main" and repo == REPO
        assert self.run_id in body and not self.pr
        target = {"id": 7, "full_name": REPO}
        self.writes.append("draft")
        self.pr = {"number": 15, "state": "open", "draft": True, "merged_at": None, "changed_files": 1,
                   "head": {"repo": target, "ref": head}, "base": {"repo": target, "ref": base},
                   "requested_reviewers": [], "requested_teams": []}
        return self.pr

    def gh(self, args):
        if args == ["api", f"repos/{REPO}"]:
            return {"id": 7, "default_branch": "main", "full_name": REPO,
                    "allow_merge_commit": self.method == "--merge", "allow_squash_merge": self.method == "--squash"}
        if args == ["api", f"repos/{REPO}/pulls/15"]:
            self.pr["head"]["sha"] = self.git("--git-dir=" + str(self.remote), "rev-parse", self.branch)
            return self.pr
        if args[-1].endswith("/reviews?per_page=100"):
            return [self.reviews]
        if args[-1].endswith("/files?per_page=100"):
            return [[{"filename": "app.py", "status": "modified", "patch": "@@ -1 +1 @@"}]]
        if args[:2] == ["pr", "view"]:
            return dict(headRefOid=self.head, baseRefName="main", statusCheckRollup=self.ci,
                        reviewDecision=self.decision, mergeStateStatus=self.merge_state)
        raise AssertionError(args)

    def write(self, args):
        if args == ["pr", "ready", "15", "--repo", REPO]:
            self.pr["draft"] = False
            self.writes.append("ready")
            return ""
        assert args == ["pr", "merge", "15", "--repo", REPO, self.method, "--match-head-commit", self.head]
        self.writes.append("merge")
        self.pr.update(merged_at="2026-01-01", merge_commit_sha="b" * 40, state="closed")
        return ""

    def step(self, **params):
        request = dict(path=str(self.path), title="Parser fix", summary="Correct parsing. Tests passed.",
                       criteria=["Parse the value"])
        return delivery.advance(self.run_id, OWNER, {**request, **params}, root=self.root, adapter=self,
                                gh_json=self.gh, gh_text=self.write)

    def finish(self):
        return parent.finish(self.run_id, "COMPLETED", repo_root=self.root, owner_id=OWNER)


@pytest.fixture
def target(tmp_path, monkeypatch):
    return Target(tmp_path, monkeypatch)


@pytest.mark.parametrize("policy", ["absent", "starter"])
@pytest.mark.parametrize("trio", [True, False])
def test_direct_objective_completes_locally_without_publication(tmp_path, monkeypatch, policy, trio):
    x = Target(tmp_path, monkeypatch, policy=policy, trio=trio)
    scope = parent.status(x.run_id, repo_root=x.root, worktree=x.path)["delivery"]
    assert scope == {"mode": "local", "requested_mode": "merge", "state": "awaiting", "repairs": 0}
    with patch.object(x, "default_branch", side_effect=AssertionError("unexpected GitHub access")):
        with pytest.raises(delivery.gate.Blocked, match="SCOPE_EXCEEDED"):
            x.step(mode="draft")
        # A later policy in the candidate cannot turn a local run into a publisher.
        assert x.step()["state"] == "local"
        assert x.finish()["outcome"] == "completed"
    assert x.writes == [] and x.record()["delivery"]["state"] == "local"
    if policy == "absent":
        assert not (x.path / ".pi").exists()


def test_default_stops_at_permitted_draft(tmp_path, monkeypatch):
    x = Target(tmp_path, monkeypatch, policy="draft")
    assert x.record()["delivery"]["mode"] == "draft"
    assert x.step()["state"] == "draft"
    assert x.finish()["outcome"] == "completed"
    assert x.writes == ["draft"]


@pytest.mark.parametrize("restriction", ["commit", "create_worktrees", "malformed", "symlink", "manual"])
def test_explicit_restrictions_keep_read_only_work_available(tmp_path, monkeypatch, restriction):
    x = Target(tmp_path, monkeypatch)
    policy_path = x.path / ".pi/autonomy.yaml"
    if restriction == "manual":
        x.policy["profile"] = "manual"
    elif restriction in ("commit", "create_worktrees"):
        x.policy["permissions"][restriction] = False
    policy_path.write_text(yaml.safe_dump(x.policy) if restriction != "malformed" else "profile: [")
    if restriction == "symlink":
        policy_path.unlink()
        policy_path.symlink_to("missing")
    x.git("add", ".pi/autonomy.yaml")
    x.git("commit", "-qm", "restrict")
    policy_path.unlink()  # A local deletion must not erase a committed restriction.
    result = parent.start(worktree=x.path / ".pi", repo_root=x.root, owner_id=OWNER,
                          pid=os.getpid(), delivery="local")
    assert result["status"] == "IN_PROGRESS"
    code = "AUTONOMY_POLICY_INVALID" if restriction in ("malformed", "symlink") else "MUTATION_AUTHORIZATION_REQUIRED"
    assert result["delivery"]["local_blocker"] == code
    with pytest.raises(parent.ParentRunError) as exc:
        parent.record_event(result["run_id"], {"kind": "checkpoint", "phase": "T1",
                            "reason": "worker_approval", "workspace_bound": True}, repo_root=x.root, owner_id=OWNER)
    assert exc.value.error_code == code
    assert x.writes == []


def test_one_objective_through_ci_review_and_verified_merge(target):
    x = target
    with pytest.raises(parent.ParentRunError, match="call orchestration_record deliver"):
        x.finish()
    assert x.step()["reason"] == "PR_READY"
    x.ci = []
    assert x.step()["state"] == "waiting"
    x.ci = [{"name": "other", "conclusion": "SUCCESS"}]
    assert x.step()["state"] == "waiting"
    x.ci.append({"name": "test", "conclusion": "SUCCESS"})
    x.decision = "REVIEW_REQUIRED"
    assert x.step()["state"] == "waiting"
    x.decision, x.merge_state = "APPROVED", "BLOCKED"
    assert x.step()["state"] == "waiting"
    assert x.writes == ["draft", "ready"]
    x.merge_state = "CLEAN"
    assert x.step()["reason"] == "MERGE_RECEIPT_PENDING"
    assert x.step()["state"] == x.step()["state"] == "merged"
    assert x.finish()["outcome"] == "completed"
    assert x.writes == ["draft", "ready", "merge"]


@pytest.mark.parametrize("reason", ["CHANGES_REQUESTED", "CHECKS_FAILED"])
def test_repairs_require_new_integration_on_the_same_pr(target, reason):
    x = target
    x.step()
    if reason == "CHANGES_REQUESTED":
        x.reviews = [{"user": {"login": "sam", "type": "User"}, "state": reason, "commit_id": x.head}]
    else:
        x.ci[0]["conclusion"] = "FAILURE"
    assert x.step()["reason"] == reason
    with pytest.raises(delivery.gate.Blocked, match="FRESH_INTEGRATION"):
        x.step()
    x.integrate()
    x.ci[0]["conclusion"] = "SUCCESS"
    if x.reviews:
        assert x.step()["state"] == "waiting"  # stale human veto
        x.reviews.append({**x.reviews[0], "state": "APPROVED", "commit_id": x.head})
    assert x.step()["reason"] == "MERGE_RECEIPT_PENDING"
    assert x.step()["state"] == "merged"
    assert x.record()["delivery"]["repairs"] == 1
    assert x.writes == ["draft", "ready", "merge"]


def test_local_and_draft_scopes_cannot_be_widened(tmp_path, monkeypatch):
    x = Target(tmp_path, monkeypatch, mode="draft")
    with pytest.raises(delivery.gate.Blocked, match="SCOPE_EXCEEDED"):
        x.step(mode="merge")
    assert x.step()["state"] == "draft"
    assert x.finish()["outcome"] == "completed"
    assert x.writes == ["draft"]


def test_policy_revocation_and_changed_head_stop_remote_writes(target):
    x = target
    x.policy["permissions"]["push_branch"] = False
    with pytest.raises(delivery.batch.AuthorityDenied):
        x.step()
    assert x.writes == []
    x.policy["permissions"]["push_branch"] = True
    x.step()
    x.policy["permissions"]["merge"]["enabled"] = False
    with pytest.raises(delivery.batch.AuthorityDenied):
        x.step()
    x.policy["permissions"]["merge"]["enabled"] = True
    x.pr["head"]["ref"] = "other-branch"
    with pytest.raises(delivery.gate.Blocked, match="PR_CHANGED"):
        x.step()
    assert x.writes == ["draft", "ready"]


def test_single_model_route_requires_new_independent_audit_for_each_commit(tmp_path, monkeypatch):
    x = Target(tmp_path, monkeypatch, trio=False)
    with patch.object(delivery, "_audit", side_effect=[("low", "criterion 1"), ("low", None)]) as audit:
        assert x.step()["state"] == "repair"
        x.integrate()
        assert x.step()["reason"] == "PR_READY"
        x.step()
        assert audit.call_count == 2
    assert x.step()["state"] == "merged"


def test_exhausted_allowance_does_not_close_or_merge(target):
    target.policy["limits"]["repair_attempts"] = 0
    target.step()
    target.ci[0]["conclusion"] = "FAILURE"
    assert target.step()["state"] == "blocked"
    assert target.writes == ["draft", "ready"]


def test_no_issue_closure_or_unsigned_diff(target):
    with pytest.raises(delivery.gate.Blocked, match="PUBLICATION_BODY_INVALID"):
        target.step(summary="Fixes #42")
    assert not target.writes


def test_prompt_replay_has_no_delivery_authority(tmp_path, monkeypatch):
    x = Target(tmp_path, monkeypatch, mode=None)
    with pytest.raises(delivery.gate.Blocked, match="NOT_AUTHORIZED"):
        x.step()
    assert not x.writes


def test_squash_only_target_and_lost_merge_response(target):
    x = target
    x.method = "--squash"
    x.step()
    write = x.write

    def lost(args):
        write(args)
        raise delivery.issue_dispatcher.DispatcherError("command timed out")

    with patch.object(x, "write", lost):
        assert x.step()["reason"] == "MERGE_RECEIPT_PENDING"
        assert x.step()["state"] == "merged"
    assert x.writes.count("merge") == 1


def test_rejected_merge_never_claims_success_or_resends(target):
    target.step()
    error = delivery.issue_dispatcher.DispatcherError("GitHub operation failed")
    with patch.object(target, "write", side_effect=error) as write:
        assert target.step()["reason"] == "MERGE_UNCONFIRMED"
        assert target.step()["state"] == "waiting"
        assert write.call_count == 1
    with pytest.raises(parent.ParentRunError, match="call orchestration_record deliver"):
        target.finish()


def test_sensitive_metadata_and_protected_changes(target):
    with pytest.raises(delivery.gate.Blocked, match="METADATA_INVALID"):
        target.step(summary="Bearer " + "x" * 24)
    assert not target.writes
    with patch.object(delivery.gate, "changed_files", return_value=[".pi/autonomy.yaml"]):
        assert target.step()["reason"] == "PROTECTED_PATH"
    assert target.writes == ["draft"]


def test_unintegrated_edits_on_same_path_cannot_be_published(target):
    (target.path / "app.py").write_text("value = 999\n")
    target.git("commit", "-qam", "unreviewed")
    with pytest.raises(delivery.gate.Blocked, match="PUBLICATION_INTEGRATION_REQUIRED"):
        target.step()
    assert target.writes == []


def test_new_base_requires_refresh_before_first_push(target):
    target.base = "a" * 40
    assert target.step()["reason"] == "BASE_CHANGED"
    assert target.writes == []


@pytest.mark.parametrize("reason", ["risk", "revoke"])
def test_authority_and_audit_risk_checked_before_ready(tmp_path, monkeypatch, reason):
    x = Target(tmp_path, monkeypatch, trio=False)

    def audit(session, prompt):
        assert "Parse the value" in prompt
        if reason == "revoke":
            x.policy["permissions"]["mark_pr_ready"] = False
        return {"verdict": "pass", "risk": "high" if reason == "risk" else "low",
                "intent_matches": True, "acceptance_criteria_met": [{"criterion": "Parse the value", "met": True}],
                "findings": []}, {}

    with patch.object(delivery.gate, "fetch_diff", return_value="diff --git a/app.py b/app.py"), \
            patch.object(delivery.audit_backends, "prepare", return_value={}) as prepare, \
            patch.object(delivery.gate, "call_cli", side_effect=audit):
        with pytest.raises(delivery.batch.AuthorityDenied):
            x.step()
    prepare.assert_called_once_with({"backend": delivery.audit_backends.CODEX, "auth": "subscription"})
    assert x.writes == ["draft"]


def test_repairs_require_same_repository_and_fresh_head(target):
    x = target
    x.step()
    x.pr["head"]["repo"] = {"id": 8, "full_name": "example/fork"}
    with pytest.raises(delivery.gate.Blocked, match="identity changed"):
        x.step()
    assert x.writes == ["draft", "ready"]
