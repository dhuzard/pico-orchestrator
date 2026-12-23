#!/usr/bin/env python3
"""Deterministic tests for the headless single-repository execution interface.

`pi` is a fake on PATH that behaves like the lifecycle extension would in print
mode: it creates (or restores) the parent run through tools/parent_orchestration.py,
stores the run id in a session entry, and then finishes, settles, crashes, or hangs
according to FAKE_PI_BEHAVIOR.
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import headless_run as hr  # noqa: E402
import provenance  # noqa: E402
import run_lease  # noqa: E402
import session_scope  # noqa: E402

FAKE_PI = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time, glob
args = sys.argv[1:]
sid = args[args.index("--session-id") + 1]
sdir = args[args.index("--session-dir") + 1]
prompt = args[args.index("--") + 1]
assert ("PI_ORCHESTRATION_RUN_V1" in prompt) or glob.glob(os.path.join(sdir, f"*_{sid}.jsonl")), \
    "a new session needs the orchestration marker"
assert "--print" in args and "--mode" in args
tools = os.environ["FAKE_PI_TOOLS"]
behavior = os.environ.get("FAKE_PI_BEHAVIOR_" + os.path.basename(os.getcwd()), os.environ.get("FAKE_PI_BEHAVIOR", "finish"))
log = os.environ.get("FAKE_PI_LOG")
def note(event):
    if log:
        with open(log, "a") as f:
            f.write(f"{time.monotonic():.6f} {event} {os.path.basename(os.getcwd())}\n")
parent = os.path.join(tools, "parent_orchestration.py")
def pcmd(*a):
    out = subprocess.run([sys.executable, parent, *a], capture_output=True, text=True)
    return json.loads(out.stdout)
existing = glob.glob(os.path.join(sdir, f"*_{sid}.jsonl"))
run_id = None
# Like the lifecycle: read the launcher's owner once, never pass it on, hand off explicitly.
owner = os.environ.pop("PI_ORCHESTRATION_LEASE_OWNER", None) or f"fake-{os.getpid()}"
handoff = ["--handoff"] if owner.startswith("headless-") else []
marker = "PI_ORCHESTRATION_RUN_V1" in prompt
if existing and marker:
    # Real lifecycle: before_agent_start settles the restored run and starts anew.
    for line in open(existing[0]):
        e = json.loads(line)
        if e.get("type") == "custom" and e.get("customType") == "pi-orchestration-parent-v1":
            # Restore (lease + checkpoint), then settle as the restored run's owner.
            pcmd("resume", e["data"]["run_id"], "--worktree", os.getcwd(), "--repo", os.environ["PI_TARGET_REPOSITORY"],
                 "--owner", owner, "--pid", str(os.getpid()), *handoff)
            pcmd("settle", e["data"]["run_id"], "--owner", owner)
    existing = []
    os.remove(glob.glob(os.path.join(sdir, f"*_{sid}.jsonl"))[0])
if existing:
    for line in open(existing[0]):
        e = json.loads(line)
        if e.get("type") == "custom" and e.get("customType") == "pi-orchestration-parent-v1":
            run_id = e["data"]["run_id"]
    # Real lifecycle restore: verify identity, take the run lease, verify the resume checkpoint.
    st = pcmd("resume", run_id, "--worktree", os.getcwd(), "--repo", os.environ["PI_TARGET_REPOSITORY"],
              "--owner", owner, "--pid", str(os.getpid()), *handoff)
    if st.get("status") != "IN_PROGRESS":
        print(json.dumps({"type": "fake", "run_id": run_id, "resume_refused": st}))
        sys.exit(4)
    session_file = existing[0]
else:
    started = pcmd("start", "--worktree", os.getcwd(), "--repo", os.environ["PI_TARGET_REPOSITORY"],
                   "--owner", owner, "--pid", str(os.getpid()))
    run_id = started["run_id"]
    session_file = os.path.join(sdir, f"20261019T000000_{sid}.jsonl")
    with open(session_file, "a") as f:
        f.write(json.dumps({"type": "custom", "customType": "pi-orchestration-parent-v1",
                            "data": {"run_id": run_id, "session_id": sid, "target_cwd": os.getcwd(), "active": True}}) + "\n")
print(json.dumps({"type": "fake", "run_id": run_id, "behavior": behavior}))
sys.stdout.flush()
note("start")
if os.environ.get("FAKE_PI_MESS") == "parent-apply":
    # What a real lead did in the #4 pilot: `git diff ... | git apply` in the parent checkout itself (#68).
    with open("README.md", "a") as tracked:
        tracked.write("applied in the parent checkout\n")
elif os.environ.get("FAKE_PI_MESS") == "parent-new-file":
    # The same, writing a new file: untracked, so reported and never refused.
    os.makedirs(os.path.join(".pi", "worktrees", "own"), exist_ok=True)
    open(os.path.join(".pi", "worktrees", "own", "f.txt"), "w").write("PICO's own worktree area\n")
    os.makedirs("generated", exist_ok=True)
    open(os.path.join("generated", "slug.py"), "w").write("new file outside any worktree\n")
elif os.environ.get("FAKE_PI_MESS"):
    # What real leads did: switch the parent checkout to a batch branch and leave a worker worktree.
    subprocess.run(["git", "switch", "-q", "-c", "pico/batch-1"], capture_output=True)
    subprocess.run(["git", "worktree", "add", "-q", "-b", "pico/task-1", os.path.join(sdir, "..", "wt-task-1")], capture_output=True)
    if os.environ["FAKE_PI_MESS"] == "dirty":
        open(os.path.join(sdir, "..", "wt-task-1", "scratch.txt"), "w").write("uncommitted\n")
here = os.path.basename(os.getcwd())
usage = os.environ.get("FAKE_PI_USAGE_" + here, os.environ.get("FAKE_PI_USAGE"))  # "<input>,<output>[,<cost>]": report worker usage like a real child
if usage:
    numbers = usage.split(",")
    event = {"kind": "usage", "backend": "claude-code", "input_tokens": int(numbers[0]), "output_tokens": int(numbers[1]),
             "total_tokens": int(numbers[0]) + int(numbers[1])}
    if len(numbers) > 2:
        event["estimated_cost_usd"] = float(numbers[2])
    subprocess.run([sys.executable, parent, "event", run_id, "--owner", owner], input=json.dumps(event),
                   capture_output=True, text=True)
if behavior == "slow":
    time.sleep(float(os.environ.get("FAKE_PI_SLEEP_" + here, os.environ.get("FAKE_PI_SLEEP", "0.4"))))
    behavior = "finish"
if behavior == "finish":
    pcmd("finish", run_id, "PARTIAL", "--owner", owner)
elif behavior == "settle":
    pcmd("settle", run_id, "--owner", owner)
elif behavior == "blocked":
    # What a real lead did on the scientific-review workspace: stop before any worker and ask for approval.
    pcmd("finish", run_id, "BLOCKED", "--blocker-code", os.environ.get("FAKE_PI_BLOCKER", "MUTATION_AUTHORIZATION_REQUIRED"),
         "--owner", owner)
elif behavior == "crash":
    note("end")
    sys.exit(3)
elif behavior == "hang":
    time.sleep(60)
note("end")
'''


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def stage_mutation_policy(checkout: Path, **grants: bool) -> None:
    """Write and stage a `.pi/autonomy.yaml` granting local mutation (create_worktrees, commit) and nothing that
    publishes; `grants` overrides single permissions. Workspace tasks launch only under a committed policy."""
    template = (Path(__file__).resolve().parent.parent / "templates" / "autonomy.yaml").read_text()
    values = {"create_worktrees": True, "commit": True, "push_branch": False, "create_pr": False, **grants}
    for name, value in values.items():
        template = re.sub(rf"^(\s+{name}:\s*)(true|false)", rf"\g<1>{'true' if value else 'false'}", template, flags=re.M)
    (checkout / ".pi").mkdir(exist_ok=True)
    (checkout / ".pi" / "autonomy.yaml").write_text(template)
    git("-C", str(checkout), "add", ".pi/autonomy.yaml")


class HeadlessFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.target = base / "target"
        self.target.mkdir()
        git("-C", str(self.target), "init", "-q")
        git("-C", str(self.target), "remote", "add", "origin", "git@github.com:acme/target.git")
        git("-C", str(self.target), "config", "user.name", "Test Operator")
        git("-C", str(self.target), "config", "user.email", "operator@example.test")
        (self.target / "README.md").write_text("# target\n")
        git("-C", str(self.target), "add", "README.md")
        git("-C", str(self.target), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
        self.state = base / "state"
        self.bin = base / "bin"
        self.bin.mkdir()
        self.pi = self.bin / "pi"
        self.pi.write_text(FAKE_PI)
        self.pi.chmod(0o755)
        self._env = dict(os.environ)
        os.environ[provenance.STATE_ENV] = str(self.state)
        os.environ["FAKE_PI_TOOLS"] = str(REPO_ROOT / "tools")
        os.environ["PI_CODING_AGENT_DIR"] = str(base / "agent")
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}"
        os.environ.pop("FAKE_PI_BEHAVIOR", None)

    def tearDown(self):
        # No detached test supervisor may still be writing when the temporary
        # state directory is removed. All workloads in this fixture are fakes.
        supervisors = []
        for path in (self.state / 'executions').glob('*/*.json'):
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            pid = record.get('pid')
            if isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(pid, 9)
                except (ProcessLookupError, PermissionError):
                    pass
            supervisors.extend(pid for pid in (record.get('supervisor_pid'), record.get('watchdog_pid'))
                               if isinstance(pid, int) and pid > 0)
        end = time.monotonic() + 7
        while time.monotonic() < end:
            remaining = []
            for pid in supervisors:
                fields = run_lease._proc_stat(pid)
                if hr.pid_alive(pid) and not (fields and fields[0] == 'Z'):
                    remaining.append(pid)
            if not remaining:
                break
            time.sleep(.05)
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()

    def start(self, execution_id="exec-1", behavior="finish", **kwargs):
        os.environ["FAKE_PI_BEHAVIOR"] = behavior
        return hr.start(target=self.target, explicit_repo="acme/target", execution_id=execution_id,
                        objective="Inspect the repository and report", pi_executable=str(self.pi), **kwargs)

    def status(self, execution_id="exec-1"):
        return hr.status(target=self.target, explicit_repo="acme/target", execution_id=execution_id)


class GitIdentityPreflightTest(HeadlessFixture):
    def setUp(self):
        super().setUp()
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        for name in list(os.environ):
            if name.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
                os.environ.pop(name)
        os.environ.pop("GIT_CONFIG_COUNT", None)

    def test_missing_identity_refuses_before_backend_or_model_and_does_not_echo_values(self):
        stage_mutation_policy(self.target)
        for field in ("name", "email"):
            with self.subTest(field=field):
                git("-C", str(self.target), "config", "--unset", f"user.{field}")
                os.environ["EMAIL"] = "fallback@example.test"
                with unittest.mock.patch.object(hr, "_backend_identity") as backend:
                    with self.assertRaises(hr.HeadlessError) as refused:
                        self.start(allow_mutation=True)
                    self.assertEqual(refused.exception.code, "GIT_IDENTITY_INVALID")
                    self.assertNotIn("fallback@example.test", refused.exception.detail)
                    backend.assert_not_called()
                self.assertFalse(list(self.state.rglob("exec-1.json")))
                git("-C", str(self.target), "config", f"user.{field}",
                    "Test Operator" if field == "name" else "operator@example.test")

    def test_malformed_values_refused_without_fallback(self):
        for variable, value in (("GIT_AUTHOR_NAME", ""), ("GIT_AUTHOR_NAME", "Bad\nName"),
                                ("GIT_COMMITTER_NAME", "Name <fake>"),
                                ("GIT_AUTHOR_EMAIL", "bad email@example.test"),
                                ("GIT_COMMITTER_EMAIL", "not-an-address")):
            with self.subTest(variable=variable, value=value):
                with self.assertRaises(hr.HeadlessError) as refused:
                    hr.git_identity_environment(self.target, {**os.environ, variable: value})
                self.assertEqual(refused.exception.code, "GIT_IDENTITY_INVALID")
        git("-C", str(self.target), "config", "user.name", "Bad\nConfig")
        with self.assertRaises(hr.HeadlessError):
            hr.git_identity_environment(self.target, dict(os.environ))

    def test_git_rejection_is_reported_without_echoing_git_stderr(self):
        with self.assertRaises(hr.HeadlessError) as refused:
            hr.git_identity_environment(self.target, {**os.environ, "GIT_AUTHOR_DATE": "invalid-private-value"})
        self.assertEqual(refused.exception.code, "GIT_IDENTITY_INVALID")
        self.assertNotIn("invalid-private-value", refused.exception.detail)

    def test_explicit_role_precedence_and_spaced_names_make_real_local_commit(self):
        git("-C", str(self.target), "config", "author.name", "Configured Author")
        git("-C", str(self.target), "config", "committer.email", "committer@example.test")
        env = {**os.environ, "GIT_AUTHOR_NAME": "Approved Author Name"}
        resolved = hr.git_identity_environment(self.target, env)
        self.assertEqual(resolved, {"GIT_AUTHOR_NAME": "Approved Author Name",
                                   "GIT_AUTHOR_EMAIL": "operator@example.test",
                                   "GIT_COMMITTER_NAME": "Test Operator",
                                   "GIT_COMMITTER_EMAIL": "committer@example.test"})
        # commit-tree uses no hooks, updates no refs and contacts no network.
        tree = git("-C", str(self.target), "rev-parse", "HEAD^{tree}")
        made = subprocess.run(["git", "-C", str(self.target), "commit-tree", tree, "-m", "identity probe"],
                              env={**env, **resolved}, capture_output=True, text=True, check=True)
        self.assertEqual(git("-C", str(self.target), "show", "-s", "--format=%an|%ae|%cn|%ce", made.stdout.strip()),
                         "Approved Author Name|operator@example.test|Test Operator|committer@example.test")

    def test_launch_receives_checked_identity_and_repeat_does_not_revalidate(self):
        stage_mutation_policy(self.target)
        with unittest.mock.patch.object(hr.subprocess, "Popen", wraps=subprocess.Popen) as spawn:
            first = self.start(allow_mutation=True)
        launches = [call for call in spawn.call_args_list if len(call.args[0]) > 2 and call.args[0][2] == "supervise"]
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0].kwargs["env"]["GIT_AUTHOR_NAME"], "Test Operator")
        self.assertEqual(launches[0].kwargs["env"]["GIT_COMMITTER_EMAIL"], "operator@example.test")
        git("-C", str(self.target), "config", "--unset", "user.name")
        again = self.start(allow_mutation=True)
        self.assertEqual(again["outcome"], "already_finished")
        self.assertEqual(again["run_id"], first["run_id"])
        self.assertEqual(again["launches"], 1)

    def test_read_only_launch_needs_no_git_identity(self):
        git("-C", str(self.target), "config", "--unset", "user.name")
        git("-C", str(self.target), "config", "--unset", "user.email")
        self.assertEqual(self.start()["status"], "exited")


class HeadlessRunTest(HeadlessFixture):
    def test_finished_run_is_recorded_and_target_untouched(self):
        before = session_scope.snapshot(str(self.target))["digest"]
        record = self.start()
        self.assertEqual(record["status"], "exited")
        self.assertEqual(record["exit_code"], 0)
        self.assertEqual(record["run"]["status"], "PARTIAL")
        self.assertTrue(record["run_id"].startswith("run-"))
        self.assertEqual(record["launches"], 1)
        self.assertEqual(record["target_repository"], "acme/target")
        self.assertEqual(session_scope.snapshot(str(self.target))["digest"], before)
        path = self.state / "executions"
        self.assertEqual(len(list(path.rglob("exec-1.json"))), 1)
        self.assertTrue(Path(record["log_path"]).is_file())
        self.assertTrue(Path(record["log_path"]).read_text().startswith('{"type": "fake"'))
        self.assertTrue(Path(record["run"]["trace_path"]).is_file())
        self.assertFalse((self.target / ".pi").exists())
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), [".git", "README.md"])

    def test_repeated_start_is_idempotent(self):
        first = self.start()
        second = self.start()
        self.assertEqual(second["outcome"], "already_finished")
        self.assertEqual(second["launches"], 1)
        self.assertEqual(second["run_id"], first["run_id"])
        runs = list((self.state / "runs").glob("run-*.json"))
        self.assertEqual(len(runs), 1)

    def test_exit_without_outcome_is_blocked(self):
        record = self.start(behavior="settle")
        self.assertEqual(record["run"]["status"], "BLOCKED")
        self.assertEqual(record["run"]["blocker_code"], "ORCHESTRATION_OUTCOME_UNRECORDED")

    def test_trio_pins_lead_and_rejects_mixed_profile_resume(self):
        os.environ["PICO_PROFILE"] = "trio"
        self.pi.write_text(FAKE_PI.replace("sid = args", """
assert args[args.index("--model") + 1] == "openai-codex/gpt-6.3-astra"
assert os.environ["PI_ORCHESTRATOR_AGY_IDENTITY"] == "test-pin"
sid = args"""))
        with unittest.mock.patch.object(hr.trio, "launch_pin", return_value="test-pin"):
            record = self.start(behavior="crash")
        self.assertEqual(record["execution_profile"], "trio")
        self.assertEqual(record["status"], "interrupted")
        del os.environ["PICO_PROFILE"]
        with self.assertRaises(hr.HeadlessError) as raised:
            self.start(resume=True)
        self.assertEqual(raised.exception.code, "EXECUTION_PROFILE_MISMATCH")

    def test_crash_requires_explicit_resume_into_same_run(self):
        crashed = self.start(behavior="crash")
        self.assertEqual(crashed["status"], "interrupted")
        self.assertEqual(crashed["exit_code"], 3)
        self.assertEqual(crashed["run"]["status"], "IN_PROGRESS")
        # A crashed execution never relaunches implicitly.
        again = self.start(behavior="finish")
        self.assertEqual(again["outcome"], "resume_required")
        self.assertEqual(again["launches"], 1)
        # The crashed process still names the lease: stale, recoverable only by an explicit takeover.
        self.assertEqual(crashed["run"]["lease"]["state"], "stale")
        self.assertEqual(crashed["run"]["lease"]["stale_reason"], "OWNER_PROCESS_DEAD")
        with self.assertRaises(hr.HeadlessError) as refused:
            self.start(behavior="finish", resume=True)
        self.assertEqual(refused.exception.code, "RUN_LEASE_STALE")
        self.assertEqual(self.status()["launches"], 1)
        with self.assertRaises(hr.HeadlessError) as invalid:
            self.start(behavior="finish", takeover=True)
        self.assertEqual(invalid.exception.code, "TAKEOVER_REQUIRES_RESUME")
        resumed = self.start(behavior="finish", resume=True, takeover=True)
        self.assertEqual(resumed["outcome"], "resumed")
        trace = provenance.get_run(hr.ROOT, crashed["run_id"])["parent_orchestration"]
        self.assertEqual([item["reason"] for item in trace["lease_takeovers"]], ["HEADLESS_RESUME_TAKEOVER"])
        self.assertEqual(trace["lease_takeovers"][0]["stale_reason"], "OWNER_PROCESS_DEAD")
        self.assertEqual([check["status"] for check in trace["resume_checks"]], ["verified"])
        # The explicit outcome released the lease.
        self.assertIsNone(resumed["run"]["lease"])
        self.assertEqual(resumed["launches"], 2)
        self.assertEqual(resumed["run_id"], crashed["run_id"])
        self.assertEqual(resumed["run"]["status"], "PARTIAL")
        self.assertEqual(len(list((self.state / "runs").glob("run-*.json"))), 1)
        # A finished run cannot be resumed again.
        final = self.start(behavior="finish", resume=True)
        self.assertEqual(final["outcome"], "already_finished")
        self.assertEqual(final["launches"], 2)

    def test_resume_refuses_a_missing_or_malformed_known_parent_before_admission(self):
        first = self.start(behavior="crash")
        trace = Path(first["run"]["trace_path"])
        original = json.loads(trace.read_text())
        trace.unlink()
        admit = unittest.mock.Mock()
        for contents in (None, "{", "[]", "{}", json.dumps(dict(original, run_id="run-other"))):
            with self.subTest(contents=contents and contents[:2]):
                if contents is not None:
                    trace.write_text(contents)
                with self.assertRaises(hr.HeadlessError) as refused:
                    self.start(resume=True, takeover=True, before_spawn=admit)
                self.assertEqual(refused.exception.code, "PARENT_PROVENANCE_UNAVAILABLE")
                admit.assert_not_called()
                self.assertEqual(self.status()["launches"], 1)
        trace.write_text(json.dumps(original))
        recovered = self.start(resume=True, takeover=True)
        self.assertEqual((recovered["outcome"], recovered["run_id"]), ("resumed", first["run_id"]))

    def test_resume_cannot_fall_back_to_a_fresh_launch_during_preflight(self):
        first = self.start(behavior="crash")
        trace = Path(first["run"]["trace_path"])
        backend = hr._backend_identity

        def lose_trace(*args):
            trace.unlink()
            return backend(*args)

        admit = unittest.mock.Mock()
        with unittest.mock.patch.object(hr, "_backend_identity", side_effect=lose_trace):
            with self.assertRaises(hr.HeadlessError) as refused:
                self.start(resume=True, takeover=True, before_spawn=admit)
        self.assertEqual(refused.exception.code, "PARENT_PROVENANCE_UNAVAILABLE")
        admit.assert_not_called()
        self.assertEqual(self.status()["launches"], 1)

    def test_parent_lost_during_admission_refuses_before_charging_or_claiming(self):
        first = self.start(behavior="crash")
        trace = Path(first["run"]["trace_path"])
        run_lease.lease_path(first["run_id"], hr.ROOT).unlink()
        with unittest.mock.patch.object(hr.budget_ledger, "reserve_launch", return_value=None) as reserve:
            with self.assertRaises(hr.HeadlessError) as refused:
                self.start(resume=True, before_spawn=trace.unlink, aggregate_ledger=self.state / "ledger")
        self.assertEqual(refused.exception.code, "PARENT_PROVENANCE_UNAVAILABLE")
        reserve.assert_not_called()
        self.assertEqual(self.status()["launches"], 1)

    def test_known_parent_needs_the_matching_active_session_before_launch(self):
        first = self.start(behavior="crash")
        session, = Path(first["session_dir"]).glob(f"*_{first['session_id']}.jsonl")
        marker = json.loads(session.read_text())
        session.unlink()
        for change in (None, {"run_id": "run-000000000000"}, {"active": False}, {"session_id": "other"}):
            with self.subTest(change=change):
                if change:
                    session.write_text(json.dumps(dict(marker, data={**marker["data"], **change})))
                with self.assertRaises(hr.HeadlessError) as refused:
                    self.start(resume=True, takeover=True)
                self.assertEqual(refused.exception.code, "PARENT_PROVENANCE_UNAVAILABLE")
                self.assertEqual(self.status()["launches"], 1)

    def test_resume_before_parent_assignment_still_starts_a_first_run(self):
        # A supervisor failure can leave an interrupted execution before Pi created its session.
        self.pi.write_text("#!/bin/sh\nexit 3\n")
        first = self.start()
        self.assertIsNone(first["run_id"])
        path = hr.execution_path(session_scope.common_dir(self.target), "exec-1")
        hr.save_record(path, dict(first, status="interrupted"))
        self.pi.write_text(FAKE_PI)
        recovered = self.start(resume=True)
        self.assertEqual(recovered["session_id"], first["session_id"])
        self.assertEqual((recovered["outcome"], recovered["run"]["status"]), ("launched", "PARTIAL"))

    def test_contradictory_execution_cannot_hide_a_previous_launch(self):
        first = self.start(behavior="crash")
        path = hr.execution_path(session_scope.common_dir(self.target), "exec-1")
        Path(first["run"]["trace_path"]).unlink()
        for change in ({"status": "created"}, {"run_id": None}, {"run_id": "run-000000000000"}):
            with self.subTest(change=change):
                hr.save_record(path, dict(first, **change))
                with self.assertRaises(hr.HeadlessError) as refused:
                    self.start(resume="run_id" in change)
                self.assertEqual(refused.exception.code, "EXECUTION_RECORD_UNREADABLE")
                self.assertEqual(json.loads(path.read_text())["launches"], 1)

    def test_unknown_execution_state_blocks_same_id_and_global_admission(self):
        first = self.start()
        path = hr.execution_path(session_scope.common_dir(self.target), "exec-1")
        for value in ("invalid", None, []):
            with self.subTest(status=value):
                hr.save_record(path, dict(first, status=value))
                with self.assertRaises(hr.HeadlessError) as refused:
                    self.start(serialize_global=True)
                self.assertEqual(refused.exception.code, "EXECUTION_RECORD_UNREADABLE")
                self.assertEqual(hr.global_execution_barriers(self.state)[0]["status"], "unreadable")
                self.assertEqual(json.loads(path.read_text())["launches"], 1)

    def test_takeover_never_displaces_a_running_holder(self):
        crashed = self.start(behavior="crash")
        path = run_lease.lease_path(crashed["run_id"], hr.ROOT)
        lease = json.loads(path.read_text())
        # Pretend the holder is a live process on this machine whose heartbeat expired.
        lease.update({"pid": os.getpid(), "pid_start": run_lease.pid_start(os.getpid()),
                      "heartbeat_at": "2026-01-01T00:00:00Z", "expires_at": "2026-01-01T00:05:00Z"})
        path.write_text(json.dumps(lease))
        with self.assertRaises(hr.HeadlessError) as alive:
            self.start(behavior="finish", resume=True, takeover=True)
        self.assertEqual(alive.exception.code, "RUN_LEASE_HOLDER_ALIVE")
        self.assertEqual(self.status()["launches"], 1)
        self.assertNotIn("lease_takeovers", provenance.get_run(hr.ROOT, crashed["run_id"])["parent_orchestration"])

    def test_budget_refusal_before_spawn_never_takes_or_leaks_a_lease(self):
        crashed = self.start(behavior="crash")
        before = run_lease.status(crashed["run_id"], repo_root=hr.ROOT)

        def refuse():
            raise hr.HeadlessError("WORKSPACE_BUDGET_EXHAUSTED", "budget spent")
        with self.assertRaises(hr.HeadlessError) as refused:
            self.start(behavior="finish", resume=True, takeover=True, before_spawn=refuse)
        self.assertEqual(refused.exception.code, "WORKSPACE_BUDGET_EXHAUSTED")
        after = run_lease.status(crashed["run_id"], repo_root=hr.ROOT)
        self.assertEqual((after["state"], after["lease"]), (before["state"], before["lease"]))
        self.assertNotIn("lease_takeovers", provenance.get_run(hr.ROOT, crashed["run_id"])["parent_orchestration"])
        self.assertEqual(self.status()["launches"], 1)

    def test_execution_liveness_rejects_a_reused_pid(self):
        launched = self.start(behavior="hang", wait=False)
        try:
            self.assertEqual(launched["pid_start"], run_lease.pid_start(launched["pid"]))
            self.assertTrue(hr.execution_alive(launched))
            if launched["pid_start"] is not None:
                # Same pid, different start time: another process now owns the pid.
                self.assertFalse(hr.execution_alive({**launched, "pid_start": "1"}))
            # Records written before the start time was kept still use the plain pid probe.
            self.assertTrue(hr.execution_alive({**launched, "pid_start": None}))
        finally:
            hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1", grace=1)
        self.assertFalse(hr.execution_alive(launched))

    def test_cancel_never_signals_a_reused_pid(self):
        launched = self.start(behavior="hang", wait=False)
        if launched["pid_start"] is None:
            self.skipTest("no /proc: pid start time unavailable")
        path = hr.execution_path(session_scope.common_dir(self.target), "exec-1")
        try:
            # The pid is alive but its start time no longer matches: another process reused it.
            record = json.loads(path.read_text())
            path.write_text(json.dumps({**record, "pid_start": "1"}))
            with unittest.mock.patch.object(hr.os, "killpg") as killpg:
                with self.assertRaises(hr.HeadlessError) as refused:
                    hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1", grace=0.2)
            killpg.assert_not_called()
            self.assertEqual(refused.exception.code, "LAUNCH_UNCERTAIN")
            self.assertTrue(hr.pid_alive(launched["pid"]), "the process holding the pid was left alone")
        finally:
            try:
                os.killpg(launched["pid"], 9)
            except ProcessLookupError:
                pass

    def test_failed_lease_handoff_stops_the_child_visibly(self):
        crashed = self.start(behavior="crash")
        real = run_lease.acquire

        def refuse_handoff(*args, **kwargs):
            if kwargs.get("handoff"):
                raise run_lease.LeaseError("RUN_LEASE_LOCK_TIMEOUT", "busy")
            return real(*args, **kwargs)
        with unittest.mock.patch.object(hr.run_lease, "acquire", side_effect=refuse_handoff):
            with self.assertRaises(hr.HeadlessError) as failed:
                self.start(behavior="hang", resume=True, takeover=True, wait=False)
        self.assertEqual(failed.exception.code, "RUN_LEASE_HANDOFF_FAILED")
        record = self.status()
        self.assertEqual((record["status"], record["lease_handoff_error"]), ("interrupted", "RUN_LEASE_LOCK_TIMEOUT"))
        self.assertIsNone(record["pid"])
        self.assertEqual(record["run_id"], crashed["run_id"])
        self.assertEqual(hr._OWN_CHILDREN, {}, "a stopped child is not left in the registry")

    def test_interrupted_process_is_detected_and_resumable(self):
        launched = self.start(behavior="hang", wait=False)
        self.assertEqual(launched["status"], "launched")
        self.assertTrue(hr.pid_alive(launched["pid"]))
        running = self.start(behavior="hang", wait=False)
        self.assertEqual(running["outcome"], "already_running")
        self.assertEqual(running["launches"], 1)
        deadline = time.monotonic() + 5
        while hr.discover_run_id(Path(launched["session_dir"]), launched["session_id"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        os.killpg(launched["pid"], 9)
        deadline = time.monotonic() + 5
        while hr.pid_alive(launched["pid"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        # Reap so the pid is not a zombie that still answers signal 0.
        try:
            os.waitpid(launched["pid"], 0)
        except ChildProcessError:
            pass
        # The anchor can die before the independent supervisor has finished
        # verifying the session and recording the interruption.
        deadline = time.monotonic() + 12
        observed = self.status()
        while observed['status'] in {'launched', 'launch_uncertain'} and time.monotonic() < deadline:
            time.sleep(.05)
            observed = self.status()
        self.assertEqual(observed["status"], "interrupted")
        blocked = self.start(behavior="finish")
        self.assertEqual(blocked["outcome"], "resume_required")
        resumed = self.start(behavior="finish", resume=True, takeover=True)
        self.assertEqual(resumed["run"]["status"], "PARTIAL")
        self.assertEqual(resumed["run_id"], observed["run_id"])

    def test_cancel_stops_the_process_and_closes_the_run(self):
        launched = self.start(behavior="hang", wait=False)
        deadline = time.monotonic() + 5
        while hr.discover_run_id(Path(launched["session_dir"]), launched["session_id"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        cancelled = hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1", grace=2)
        try:
            os.waitpid(launched["pid"], 0)
        except ChildProcessError:
            pass
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse(hr.pid_alive(launched["pid"]))
        self.assertEqual(cancelled["run"]["status"], "BLOCKED")
        self.assertEqual(cancelled["run"]["blocker_code"], "EXECUTION_CANCELLED")
        again = self.start(behavior="finish")
        self.assertEqual(again["outcome"], "already_finished")

    def test_cancel_finished_execution_preserves_terminal_result(self):
        finished = self.start(behavior="finish")
        self.assertEqual((finished["status"], finished["run"]["status"]), ("exited", "PARTIAL"))
        with unittest.mock.patch.object(hr.os, "killpg") as killpg:
            cancelled = hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1")
        killpg.assert_not_called()
        self.assertEqual(cancelled["status"], "exited")
        self.assertEqual(cancelled.get("outcome"), finished.get("outcome"))
        self.assertEqual(cancelled["run"], finished["run"])
        self.assertEqual(self.status()["status"], "exited")

    def test_concurrent_starts_with_one_id_launch_at_most_one_child(self):
        # Widen the window between reading the record and launching, where an
        # unlocked start would let both callers see "not running".
        original = hr.mutation_permitted

        def slow_check(worktree):
            time.sleep(0.3)
            return original(worktree)

        barrier = threading.Barrier(2)
        results, errors = [], []

        def launch():
            barrier.wait()
            try:
                results.append(self.start(behavior="hang", wait=False))
            except Exception as exc:  # surfaced below
                errors.append(exc)

        os.environ["FAKE_PI_BEHAVIOR"] = "hang"
        with unittest.mock.patch.object(hr, "mutation_permitted", slow_check):
            threads = [threading.Thread(target=launch) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        pids = {r["pid"] for r in results if r.get("outcome") == "launched"}
        try:
            self.assertEqual(errors, [])
            self.assertIn(sorted(r["outcome"] for r in results), (["already_running", "launched"], ["launch_uncertain", "launched"]))
            self.assertEqual(len(pids), 1)
            self.assertEqual(self.status()["launches"], 1)
        finally:
            for pid in pids:
                try:
                    os.killpg(pid, 9)
                    os.waitpid(pid, 0)
                except (ProcessLookupError, ChildProcessError):
                    pass

    def test_mutating_policy_requires_explicit_authorization(self):
        (self.target / ".pi").mkdir()
        shutil.copy(REPO_ROOT / "templates" / "autonomy.yaml", self.target / ".pi" / "autonomy.yaml")
        with self.assertRaises(hr.HeadlessError) as ctx:
            self.start()
        self.assertEqual(ctx.exception.code, "MUTATION_NOT_AUTHORIZED")
        self.assertIn("commit", ctx.exception.detail)
        self.assertEqual(len(list((self.state / "runs").glob("run-*.json"))) if (self.state / "runs").exists() else 0, 0)
        record = self.start(allow_mutation=True)
        self.assertEqual(record["run"]["status"], "PARTIAL")
        self.assertTrue(record["mutation_allowed"])

    def test_repository_identity_fails_closed(self):
        with self.assertRaises(hr.HeadlessError) as ctx:
            hr.start(target=self.target, explicit_repo="acme/other", execution_id="exec-1", objective="x",
                     pi_executable=str(self.pi))
        self.assertEqual(ctx.exception.code, "TARGET_REPOSITORY_CONFLICT")
        with self.assertRaises(hr.HeadlessError) as ctx:
            hr.start(target=self.target, explicit_repo="acme/target", execution_id="../escape", objective="x",
                     pi_executable=str(self.pi))
        self.assertEqual(ctx.exception.code, "EXECUTION_ID_INVALID")
        with self.assertRaises(hr.HeadlessError) as ctx:
            hr.start(target=self.target, explicit_repo="acme/target", execution_id="exec-1",
                     objective="use ghp_abcdefghijklmnopqrstuvwxyz1234 please", pi_executable=str(self.pi))
        self.assertEqual(ctx.exception.code, "OBJECTIVE_INVALID")
        with self.assertRaises(hr.HeadlessError) as ctx:
            self.status("never-started")
        self.assertEqual(ctx.exception.code, "EXECUTION_UNKNOWN")
        with self.assertRaises(hr.HeadlessError) as ctx:
            self.start(resume=True)
        self.assertEqual(ctx.exception.code, "EXECUTION_UNKNOWN")

    def test_execution_id_is_bound_to_one_repository(self):
        self.start()
        other = Path(self._tmp.name) / "other"
        other.mkdir()
        git("-C", str(other), "init", "-q")
        git("-C", str(other), "remote", "add", "origin", "git@github.com:acme/other.git")
        # A different repository has a different state key, so the same id is simply unknown there.
        with self.assertRaises(hr.HeadlessError) as ctx:
            hr.status(target=other, explicit_repo="acme/other", execution_id="exec-1")
        self.assertEqual(ctx.exception.code, "EXECUTION_UNKNOWN")

    def test_checkout_is_restored_and_clean_worktrees_kept(self):
        os.environ["FAKE_PI_MESS"] = "clean"
        record = self.start()
        cleanup = record["checkout"]
        self.assertTrue(cleanup["restored"])
        self.assertEqual(cleanup["branch_after"], cleanup["branch_before"])
        self.assertFalse(cleanup["branch_before"].startswith("pico/"))
        self.assertEqual(git("-C", str(self.target), "branch", "--show-current"), cleanup["branch_before"])
        self.assertEqual(cleanup["removed_worktrees"], [])
        self.assertEqual(len(cleanup["kept_worktrees"]), 1)
        self.assertEqual(len(git("-C", str(self.target), "worktree", "list").splitlines()), 2)
        branches = git("-C", str(self.target), "branch", "--format=%(refname:short)").split()
        self.assertIn("pico/batch-1", branches)  # the work is kept on its branches
        self.assertIn("pico/task-1", branches)

    def _check_ignored_file_collision(self):
        before = hr.checkout_state(self.target)
        git("-C", str(self.target), "switch", "-c", "temporary")
        git("-C", str(self.target), "rm", "README.md")
        (self.target / ".gitignore").write_text("README.md\n")
        git("-C", str(self.target), "add", ".gitignore")
        git("-C", str(self.target), "commit", "-qm", "ignore local notes")
        notes = self.target / "README.md"
        notes.write_text("local notes\n")
        cleanup = hr.restore_checkout(self.target, before)
        self.assertEqual(notes.read_text(), "local notes\n")
        self.assertFalse(cleanup["restored"])
        self.assertEqual(cleanup["branch_after"], "temporary")
        self.assertEqual(cleanup["left_reason"], "git switch failed")

    def test_restore_preserves_ignored_file_on_branch_collision(self):
        self._check_ignored_file_collision()

    def test_restore_preserves_ignored_file_on_detached_collision(self):
        git("-C", str(self.target), "switch", "--detach")
        self._check_ignored_file_collision()

    def test_restore_does_not_switch_if_status_failed(self):
        before = hr.checkout_state(self.target)
        git("-C", str(self.target), "switch", "-c", "temporary")
        original = hr._git

        def status_failure(checkout, *args):
            if args[0] == "status":
                return subprocess.CompletedProcess(args, 1, stdout="")
            return original(checkout, *args)

        with unittest.mock.patch.object(hr, "_git", side_effect=status_failure):
            cleanup = hr.restore_checkout(self.target, before)
        self.assertFalse(cleanup["restored"])
        self.assertEqual(cleanup["branch_after"], "temporary")
        self.assertIsNone(cleanup["dirty_count"])
        self.assertEqual(cleanup["left_reason"], "git status failed")

    def test_restore_keeps_unrelated_worktree_created_during_run(self):
        before = hr.checkout_state(self.target)
        other = Path(self._tmp.name) / "developer-worktree"
        git("-C", str(self.target), "worktree", "add", "--detach", str(other))
        cleanup = hr.restore_checkout(self.target, before)
        self.assertEqual(cleanup["removed_worktrees"], [])
        self.assertIn(other.resolve(), [Path(path).resolve() for path in cleanup["kept_worktrees"]])
        self.assertTrue((other / "README.md").exists())
        self.assertIn(other.resolve(), [Path(path).resolve() for path in hr.checkout_state(self.target)["worktrees"]])

    def test_dirty_worktrees_and_checkouts_are_never_touched(self):
        os.environ["FAKE_PI_MESS"] = "dirty"
        record = self.start()
        self.assertEqual((len(record["checkout"]["kept_worktrees"]), record["checkout"]["removed_worktrees"]), (1, []))
        self.assertTrue(record["checkout"]["restored"])  # the parent checkout itself was clean
        os.environ["FAKE_PI_MESS"] = "clean"
        git("-C", str(self.target), "branch", "-D", "pico/batch-1")
        (self.target / "README.md").write_text("edited but not committed\n")
        os.environ["FAKE_PI_BEHAVIOR"] = "finish"
        record = hr.start(target=self.target, explicit_repo="acme/target", execution_id="exec-dirty",
                          objective="Inspect", pi_executable=str(self.pi))
        self.assertFalse(record["checkout"]["restored"])
        self.assertEqual(record["checkout"]["left_reason"], "uncommitted changes in the checkout")

    def test_changes_left_in_the_parent_checkout_are_recorded_and_kept(self):
        os.environ["FAKE_PI_MESS"] = "clean"
        clean = self.start()
        self.assertEqual((clean["checkout"]["dirty_files"], clean["checkout"]["dirty_count"]), ([], 0))
        self.assertEqual((clean["checkout"]["new_untracked"], clean["checkout"]["new_untracked_count"]), ([], 0))
        os.environ["FAKE_PI_MESS"] = "parent-apply"
        os.environ["FAKE_PI_BEHAVIOR"] = "finish"
        record = hr.start(target=self.target, explicit_repo="acme/target", execution_id="exec-apply",
                          objective="Inspect", pi_executable=str(self.pi))
        self.assertEqual((record["checkout"]["dirty_files"], record["checkout"]["dirty_count"]), (["README.md"], 1))
        self.assertIn("applied in the parent checkout", (self.target / "README.md").read_text())  # never cleaned

    def test_new_untracked_entries_are_reported_but_not_refused_or_removed(self):
        (self.target / "scratch.txt").write_text("there before the run\n")
        os.environ["FAKE_PI_MESS"] = "parent-new-file"
        record = self.start()
        cleanup = record["checkout"]
        # Only what appeared during the run, an untracked directory as one entry, PICO's .pi/worktrees/ excluded.
        self.assertEqual((cleanup["new_untracked"], cleanup["new_untracked_count"]), (["generated/"], 1))
        self.assertEqual((cleanup["dirty_files"], cleanup["dirty_count"]), ([], 0))
        self.assertTrue((self.target / "generated" / "slug.py").is_file())

    def test_tracked_changes_ignore_untracked_files_and_name_renames_once(self):
        self.assertEqual(hr.tracked_changes(self.target), [])
        (self.target / "scratch.txt").write_text("untracked\n")
        self.assertEqual(hr.tracked_changes(self.target), [])
        git("-C", str(self.target), "mv", "README.md", "README.rst")
        self.assertEqual(hr.tracked_changes(self.target), ["README.rst"])
        self.assertIsNone(hr.tracked_changes(Path(self._tmp.name) / "not-a-checkout"))

    def test_resume_prompt_never_carries_the_run_marker(self):
        self.assertNotIn("PI_ORCHESTRATION_RUN_V1", hr.RESUME_PROMPT)
        self.assertIn("orchestration_record", hr.RESUME_PROMPT)
        # The model must be able to match the lifecycle's visible status text.
        self.assertIn("is ready", hr.RESUME_PROMPT)
        self.assertIn("explicit outcome", hr.RESUME_PROMPT)

    def test_resume_prompt_treats_a_required_reroute_as_the_next_step(self):
        # The #4 pilot: the resumed lead got the reroute reply, which then began with BLOCKED, and stopped as this
        # prompt told it to (#69). The prompt names the extension's exact reply, which never says BLOCKED.
        extension = (REPO_ROOT / "extensions" / "orchestration-lifecycle.ts").read_text(encoding="utf-8")
        marker = "NEXT STEP (PARENT_ROUTE_RECHECK_REQUIRED)"
        self.assertIn(f"`{marker}: the run is active and not stopped.", extension)
        self.assertIn(marker, hr.RESUME_PROMPT)
        self.assertLess(hr.RESUME_PROMPT.index(marker), hr.RESUME_PROMPT.index("BLOCKED, stop"))
        self.assertIn("rerun route_task", hr.RESUME_PROMPT)

    def test_cancel_closes_run_before_a_graceful_shutdown_can_settle_it(self):
        launched = self.start(behavior="hang", wait=False)
        deadline = time.monotonic() + 5
        while hr.discover_run_id(Path(launched["session_dir"]), launched["session_id"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        run_id = hr.discover_run_id(Path(launched["session_dir"]), launched["session_id"])
        signals = []
        import execution_supervisor as supervisor
        signal_owner, signal_name = ((supervisor, 'pidfd_send') if sys.platform == 'linux' else (os, 'killpg'))
        real_signal = getattr(signal_owner, signal_name)
        def observe(*args, **kwargs):
            # At signal time the run must already be terminal with the cancellation code.
            signals.append(hr.run_status(run_id)["blocker_code"])
            return real_signal(*args, **kwargs)
        with unittest.mock.patch.object(signal_owner, signal_name, side_effect=observe):
            hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1", grace=2)
        try:
            os.waitpid(launched["pid"], 0)
        except ChildProcessError:
            pass
        self.assertEqual(signals[0], "EXECUTION_CANCELLED")
        self.assertTrue(all(code == 'EXECUTION_CANCELLED' for code in signals))

    def test_prompt_carries_marker_and_objective(self):
        prompt = hr.build_prompt("Review the parser")
        self.assertIn("PI_ORCHESTRATION_RUN_V1", prompt)
        self.assertIn("Review the parser", prompt)
        self.assertNotIn("$ARGUMENTS", prompt)
        self.assertFalse(prompt.startswith("---"))

    def test_cli(self):
        def run(args):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = hr.main(args)
            return rc, json.loads(out.getvalue())
        os.environ["FAKE_PI_BEHAVIOR"] = "settle"
        rc, data = run(["start", "--target", str(self.target), "--repo", "acme/target", "--execution-id", "cli-1",
                        "--objective", "inspect", "--pi", str(self.pi)])
        self.assertEqual(rc, 1)
        self.assertEqual(data["run"]["blocker_code"], "ORCHESTRATION_OUTCOME_UNRECORDED")
        os.environ["FAKE_PI_BEHAVIOR"] = "finish"
        rc, data = run(["start", "--target", str(self.target), "--repo", "acme/target", "--execution-id", "cli-2",
                        "--objective", "inspect", "--pi", str(self.pi)])
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        rc, data = run(["status", "--target", str(self.target), "--repo", "acme/target", "--execution-id", "cli-2"])
        self.assertEqual(rc, 0)
        rc, data = run(["status", "--target", str(self.target), "--repo", "acme/target", "--execution-id", "nope"])
        self.assertEqual(rc, 1)
        self.assertEqual(data["error_code"], "EXECUTION_UNKNOWN")


REAL_BOOT_ELAPSED = hr.boot_elapsed


class FakeClock:
    """Injectable wall clock: tests move time explicitly instead of sleeping."""

    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class ExecutionTimeLimitTest(HeadlessFixture):
    """Wall-clock limit per execution, with a fake child (`hang`) and a fake clock."""

    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        patch = unittest.mock.patch.object(hr, "clock", self.clock)
        patch.start()
        self.addCleanup(patch.stop)
        # The fake wall clock drives these tests; test_boot_clock_ignores_wall_clock_jumps covers /proc.
        boot = unittest.mock.patch.object(hr, "boot_elapsed", lambda record: None)
        boot.start()
        self.addCleanup(boot.stop)

    def launch_hanging(self, execution_id="exec-1", **kwargs):
        launched = self.start(execution_id=execution_id, behavior="hang", wait=False, **kwargs)
        deadline = time.monotonic() + 5
        while hr.discover_run_id(Path(launched["session_dir"]), launched["session_id"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.addCleanup(self.reap, launched["pid"])
        return launched

    @staticmethod
    def reap(pid):
        try:
            os.killpg(pid, 9)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    def test_no_limit_means_no_deadline_and_no_stop(self):
        launched = self.launch_hanging()
        for key in ("max_duration_seconds", "deadline_at", "deadline_epoch"):
            self.assertNotIn(key, launched)
        self.clock.now += 10 ** 7
        record = self.status()
        self.assertEqual((record["status"], record["outcome"]), ("launched", "launched"))
        self.assertNotIn("stop_reason", record)
        self.assertTrue(hr.execution_alive(record))

    def test_limit_is_recorded_at_launch(self):
        launched = self.launch_hanging(max_duration_seconds=90)
        self.assertEqual(launched["max_duration_seconds"], 90)
        self.assertEqual(launched["deadline_epoch"], self.clock.now + 90)
        self.assertRegex(launched["deadline_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(hr.time_limit_remaining(launched), 90)

    def test_under_the_limit_the_child_keeps_running(self):
        launched = self.launch_hanging(max_duration_seconds=100)
        self.clock.now += 99.9
        record = self.status()
        self.assertEqual(record["status"], "launched")
        self.assertTrue(hr.pid_alive(launched["pid"]))
        self.assertEqual(record["run"]["status"], "IN_PROGRESS")

    def test_at_the_limit_the_child_is_cancelled_with_a_distinct_reason(self):
        launched = self.launch_hanging(max_duration_seconds=100)
        self.clock.now += 100
        record = self.status()
        self.assertEqual((record["status"], record["outcome"]), ("cancelled", "time_limit"))
        self.assertEqual(record["stop_reason"], "EXECUTION_TIME_LIMIT")
        self.assertEqual(record["time_limit"]["max_duration_seconds"], 100)
        self.assertEqual(record["time_limit"]["elapsed_seconds"], 100.0)
        self.assertIsNone(record["pid"])
        self.assertFalse(hr.execution_alive(launched))
        # The parent run is not left in progress: BLOCKED with the limit's code, not the operator cancel's.
        self.assertEqual(record["run"]["status"], "BLOCKED")
        self.assertEqual(record["run"]["blocker_code"], "EXECUTION_TIME_LIMIT")
        # Stopped is final for this execution id until an explicit new launch.
        again = self.status()
        self.assertEqual((again["status"], again["stop_reason"]), ("cancelled", "EXECUTION_TIME_LIMIT"))

    def test_over_the_limit_is_enforced_the_same_way(self):
        self.launch_hanging(max_duration_seconds=5)
        self.clock.now += 3600
        record = self.status()
        self.assertEqual(record["stop_reason"], "EXECUTION_TIME_LIMIT")
        self.assertEqual(record["time_limit"]["elapsed_seconds"], 3600.0)

    def test_a_reused_pid_is_never_signalled_at_the_deadline(self):
        launched = self.launch_hanging(max_duration_seconds=10)
        if launched["pid_start"] is None:
            self.skipTest("no /proc: pid start time unavailable")
        path = hr.execution_path(session_scope.common_dir(self.target), "exec-1")
        record = json.loads(path.read_text())
        path.write_text(json.dumps({**record, "pid_start": "1"}))
        self.clock.now += 11
        with unittest.mock.patch.object(hr.os, "killpg") as killpg:
            observed = self.status()
        killpg.assert_not_called()
        self.assertNotEqual(observed["status"], "cancelled")
        self.assertEqual(observed["child_gone_reason"], "PID_REUSED")
        self.assertEqual(observed["status"], "launch_uncertain")
        self.assertEqual(observed["stop_reason"], "SESSION_TERMINATION_UNCONFIRMED")
        self.assertTrue(hr.pid_alive(launched["pid"]), "the process holding the pid was left alone")

    def test_a_child_that_ended_before_the_deadline_keeps_its_own_outcome(self):
        finished = self.start(behavior="finish", max_duration_seconds=100)
        self.clock.now += 1000
        record = self.status()
        self.assertEqual((record["status"], record["run"]["status"]), ("exited", "PARTIAL"))
        self.assertNotIn("stop_reason", record)
        self.assertEqual(record["max_duration_seconds"], finished["max_duration_seconds"])

    def test_a_waiting_launcher_enforces_the_limit_itself(self):
        # Give the fake lifecycle a realistic startup budget. The independent
        # watchdog must fire without advancing the launcher's patched clock.
        started = time.monotonic()
        record = self.start(behavior="hang", max_duration_seconds=4)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual((record["status"], record["outcome"]), ("cancelled", "time_limit"))
        self.assertEqual(record["stop_reason"], "EXECUTION_TIME_LIMIT")
        self.assertEqual(record["run"]["status"], "BLOCKED")
        self.assertEqual(record["run"]["blocker_code"], "EXECUTION_TIME_LIMIT")
        self.assertIsNone(record["pid"])
        self.assertLess(record["exit_code"], 0)

    def test_a_waiting_launcher_records_the_signal_when_cancelled_from_elsewhere(self):
        results = []
        thread = threading.Thread(target=lambda: results.append(self.start(behavior="hang")))
        thread.start()
        path = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            found = list((self.state / "executions").rglob("exec-1.json"))
            if found and json.loads(found[0].read_text()).get("status") == "launched":
                path = found[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(path)
        while hr.discover_run_id(Path(json.loads(path.read_text())["session_dir"]),
                                 json.loads(path.read_text())["session_id"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1", grace=2)
        thread.join(10)
        self.assertEqual((results[0]["status"], results[0]["outcome"]), ("cancelled", "cancelled"))
        self.assertLess(results[0]["exit_code"], 0)

    def test_boot_clock_ignores_wall_clock_jumps(self):
        launched = self.launch_hanging(max_duration_seconds=100)
        if launched["pid_start"] is None or not Path("/proc/uptime").exists():
            self.skipTest("no /proc")
        with unittest.mock.patch.object(hr, "boot_elapsed", REAL_BOOT_ELAPSED):
            self.clock.now += 10 ** 6  # the wall clock jumps a million seconds: the child has not run that long
            self.assertEqual(self.status()["status"], "launched")
            self.assertLess(hr.boot_elapsed(launched), 30)
            self.assertEqual(round(hr.time_limit_remaining(launched)), round(100 - hr.boot_elapsed(launched)))
            # And a child that really ran past its limit on the boot clock is stopped with the wall clock untouched.
            with unittest.mock.patch.object(hr, "boot_elapsed", lambda record: 101.0):
                self.assertEqual(self.status()["stop_reason"], "EXECUTION_TIME_LIMIT")

    def test_invalid_limits_are_refused_before_anything_launches(self):
        for bad in (0, -5, True, "60", 1.5):
            with self.assertRaises(hr.HeadlessError) as refused:
                self.start(behavior="hang", wait=False, max_duration_seconds=bad)
            self.assertEqual(refused.exception.code, "MAX_DURATION_INVALID")
        self.assertEqual(list((self.state / "executions").rglob("*.json")), [])

    def test_resume_preserves_original_deadline_and_refuses_extensions(self):
        crashed = self.start(behavior="crash", max_duration_seconds=50)
        self.assertEqual(crashed["status"], "interrupted")
        with self.assertRaises(hr.HeadlessError) as mismatch:
            self.start(behavior="hang", wait=False, resume=True, takeover=True, max_duration_seconds=70)
        self.assertEqual(mismatch.exception.code, "MAX_DURATION_MISMATCH")
        self.clock.now += 10
        resumed = self.start(behavior="hang", wait=False, resume=True, takeover=True)
        self.addCleanup(self.reap, resumed["pid"])
        self.assertEqual(resumed["deadline_epoch"], crashed["deadline_epoch"])
        self.assertEqual(resumed["max_duration_seconds"], 50)
        self.assertEqual(resumed["run_id"], crashed["run_id"])
        self.clock.now += 50
        self.assertEqual(self.status()["stop_reason"], "EXECUTION_TIME_LIMIT")
        other = self.start(execution_id="exec-2", behavior="crash", max_duration_seconds=50)
        self.clock.now += 51
        with self.assertRaises(hr.HeadlessError) as expired:
            self.start(execution_id="exec-2", behavior="hang", wait=False, resume=True, takeover=True)
        self.assertEqual(expired.exception.code, "EXECUTION_TIME_LIMIT")
        self.assertEqual(other["max_duration_seconds"], 50)

    def test_resume_after_a_time_limit_stop_needs_a_new_execution(self):
        self.launch_hanging(max_duration_seconds=10)
        self.clock.now += 10
        stopped = self.status()
        self.assertEqual(stopped["stop_reason"], "EXECUTION_TIME_LIMIT")
        # The parent run was settled BLOCKED, so neither a repeat start nor a resume resurrects it.
        for resume in (False, True):
            result = self.start(behavior="finish", resume=resume, takeover=resume, max_duration_seconds=10)
            self.assertEqual(result["outcome"], "already_finished")
            self.assertEqual(result["launches"], 1)
            self.assertEqual(result["stop_reason"], "EXECUTION_TIME_LIMIT")
        # An explicit new launch (a new execution id, hence a new run) starts its own window.
        fresh = self.start(execution_id="exec-new", behavior="hang", wait=False, max_duration_seconds=10)
        self.addCleanup(self.reap, fresh["pid"])
        self.assertEqual(fresh["deadline_epoch"], self.clock.now + 10)

    def test_cancel_after_a_time_limit_stop_keeps_the_outcome(self):
        self.launch_hanging(max_duration_seconds=10)
        self.clock.now += 10
        self.status()
        cancelled = hr.cancel(target=self.target, explicit_repo="acme/target", execution_id="exec-1", grace=1)
        self.assertEqual((cancelled["status"], cancelled["outcome"]), ("cancelled", "time_limit"))
        self.assertEqual(cancelled["run"]["blocker_code"], "EXECUTION_TIME_LIMIT")

    def test_cli_max_duration(self):
        def run(args):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = hr.main(args)
            return rc, json.loads(out.getvalue())
        base = ["--target", str(self.target), "--repo", "acme/target"]
        os.environ["FAKE_PI_BEHAVIOR"] = "hang"
        rc, data = run(["start", *base, "--pi", str(self.pi), "--execution-id", "cli-1", "--objective", "inspect",
                        "--no-wait", "--max-duration", "120"])
        self.assertEqual(rc, 0)
        self.addCleanup(self.reap, data["pid"])
        self.assertEqual(data["max_duration_seconds"], 120)
        self.assertEqual(data["deadline_epoch"], self.clock.now + 120)
        rc, data = run(["start", *base, "--pi", str(self.pi), "--execution-id", "cli-2", "--objective", "inspect",
                        "--no-wait", "--max-duration", "0"])
        self.assertEqual((rc, data["error_code"]), (1, "MAX_DURATION_INVALID"))
        self.clock.now += 120
        rc, data = run(["status", *base, "--execution-id", "cli-1"])
        self.assertEqual(data["stop_reason"], "EXECUTION_TIME_LIMIT")
        self.assertEqual(rc, 0)



class SupervisionFaultTest(HeadlessFixture):
    def test_gate_exits_without_starting_work_after_owner_dies(self):
        marker = self.state / 'ran'
        read_fd, write_fd = os.pipe()
        result_read, result_write = os.pipe()
        child = subprocess.Popen([sys.executable, str(REPO_ROOT / 'tools' / 'execution_supervisor.py'),
                                  'gate', str(read_fd), str(result_write), sys.executable, '-c',
                                  f'from pathlib import Path; Path({str(marker)!r}).touch()'],
                                 pass_fds=(read_fd, result_write), start_new_session=True)
        os.close(read_fd)
        os.close(write_fd)
        os.close(result_write)
        self.assertEqual(child.wait(timeout=5), 125)
        os.close(result_read)
        self.assertFalse(marker.exists())

    def test_supervisor_dies_after_spawn_before_pid_registration(self):
        path = self.state / 'gate-test.json'
        marker = self.state / 'started'
        record = {'record_version': hr.RECORD_VERSION, 'status': 'launching', 'launches': 0}
        hr.save_record(path, record)
        config = {'path': str(path), 'log_path': str(self.state / 'gate.log'), 'cwd': str(self.target),
                  'argv': [sys.executable, '-c', f'from pathlib import Path; Path({str(marker)!r}).touch()'],
                  'continuing': False, 'monotonic_deadline': None}
        with hr.locked_record(path):
            owner = subprocess.Popen([sys.executable, str(REPO_ROOT / 'tools' / 'execution_supervisor.py'),
                                      'supervise'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                owner.stdin.write(json.dumps(config).encode())
                owner.stdin.close()
                end = time.monotonic() + 5
                spawned = False
                while time.monotonic() < end:
                    listing = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True, check=True)
                    spawned = any(len(parts) == 2 and parts[1] == str(owner.pid)
                                  for parts in (line.split() for line in listing.stdout.splitlines()))
                    if spawned:
                        break
                    time.sleep(.02)
                self.assertTrue(spawned, 'supervisor never spawned its gated child')
                os.kill(owner.pid, 9)
                owner.wait(timeout=5)
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.wait()
        self.assertEqual(hr.load_record(path)['status'], 'launching')
        self.assertFalse(marker.exists())

    def test_supervisor_death_stops_the_registered_child(self):
        launched = self.start(behavior='hang', wait=False, max_duration_seconds=30)
        self.addCleanup(ExecutionTimeLimitTest.reap, launched['pid'])
        os.kill(launched['supervisor_pid'], 9)
        path = hr.execution_path(session_scope.common_dir(self.target), 'exec-1')
        end = time.monotonic() + 8
        while time.monotonic() < end:
            record = hr.load_record(path)
            if record['status'] == 'interrupted':
                break
            time.sleep(.05)
        self.assertEqual(record['status'], 'interrupted')
        self.assertEqual(record['stop_reason'], 'SUPERVISOR_LOST')
        self.assertFalse(hr.execution_alive(launched))

    def test_watchdog_death_stops_the_registered_child(self):
        launched = self.start(behavior='hang', wait=False, max_duration_seconds=30)
        self.addCleanup(ExecutionTimeLimitTest.reap, launched['pid'])
        os.kill(launched['watchdog_pid'], 9)
        path = hr.execution_path(session_scope.common_dir(self.target), 'exec-1')
        end = time.monotonic() + 8
        while time.monotonic() < end:
            record = hr.load_record(path)
            if record['status'] == 'interrupted':
                break
            time.sleep(.05)
        self.assertEqual(record['status'], 'interrupted')
        self.assertEqual(record['stop_reason'], 'WATCHDOG_LOST')
        self.assertFalse(hr.execution_alive(launched))

    def test_deadline_fires_without_status_or_dispatcher(self):
        launched = self.start(behavior='hang', wait=False, max_duration_seconds=1)
        self.addCleanup(ExecutionTimeLimitTest.reap, launched['pid'])
        path = hr.execution_path(session_scope.common_dir(self.target), 'exec-1')
        end = time.monotonic() + 8
        while time.monotonic() < end:
            record = hr.load_record(path)
            if record['status'] == 'cancelled':
                break
            time.sleep(.05)
        self.assertEqual(record['status'], 'cancelled')
        self.assertEqual(record['stop_reason'], 'EXECUTION_TIME_LIMIT')
        self.assertFalse(hr.execution_alive(launched))

    def test_launch_intent_is_never_automatically_interrupted(self):
        record = self.start(behavior='hang', wait=False)
        child_pid = record['pid']
        path = hr.execution_path(session_scope.common_dir(self.target), 'exec-1')
        with hr.locked_record(path):
            record = hr.load_record(path)
            record.update(status='launching', pid=None)
            hr.save_record(path, record)
        try:
            observed = self.status()
            self.assertEqual(observed['status'], 'launching')
            with self.assertRaises(hr.HeadlessError):
                hr.cancel(target=self.target, explicit_repo='acme/target', execution_id='exec-1')
        finally:
            ExecutionTimeLimitTest.reap(child_pid)

    def test_legacy_live_pid_without_verifiable_birth_time_is_uncertain(self):
        record = {'status': 'launched', 'pid': 123, 'pid_start': '100',
                  'session_dir': str(self.state), 'session_id': 'old', 'run_id': None}
        with unittest.mock.patch.object(hr, 'pid_alive', return_value=True), \
             unittest.mock.patch.object(run_lease, 'pid_start', return_value=None):
            self.assertEqual(hr.refresh(record)['status'], 'launch_uncertain')
            self.assertFalse(hr.execution_alive(record))

    def test_supervised_live_pid_with_unavailable_birth_time_is_uncertain(self):
        import execution_supervisor
        record = {'status': 'launched', 'pid': 123, 'process_identity': 'proc:100',
                  'session_dir': str(self.state), 'session_id': 'new', 'run_id': None}
        with unittest.mock.patch.object(hr, 'pid_alive', return_value=True), \
             unittest.mock.patch.object(execution_supervisor, 'identity', return_value=None):
            self.assertEqual(hr.refresh(record)['status'], 'launch_uncertain')

    def _forking_session(self, leader_exits, kill_anchor=False, separate_group=True):
        import execution_supervisor
        marker = self.state / ('normal-worker.json' if leader_exits else 'deadline-worker.json')
        path = self.state / 'executions' / 'fork-test' / 'record.json'
        timeout = 4 if not leader_exits else 20
        now = time.time()
        record = {'record_version': hr.RECORD_VERSION, 'status': 'launching', 'launches': 0,
                  'session_dir': str(self.state), 'session_id': 'fork-test', 'run_id': None,
                  'max_duration_seconds': timeout, 'deadline_epoch': now + timeout,
                  'deadline_at': hr._iso(now + timeout)}
        hr.save_record(path, record)
        script = """import json, os, signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
read_fd, write_fd = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(read_fd)
    if sys.argv[3] == 'separate':
        os.setpgid(0, 0)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with open(sys.argv[1] + '.tmp', 'w') as f:
        json.dump({'pid': os.getpid(), 'leader_pid': os.getppid(),
                   'pgid': os.getpgrp(), 'sid': os.getsid(0)}, f)
    os.replace(sys.argv[1] + '.tmp', sys.argv[1])
    os.write(write_fd, b'R')
    while True: time.sleep(1)
os.close(write_fd)
os.read(read_fd, 1)
if sys.argv[2] == 'exit':
    sys.exit(0)
while True: time.sleep(1)
"""
        config = {'path': str(path), 'log_path': str(self.state / 'fork-test.log'), 'cwd': str(self.target),
                  'argv': [sys.executable, '-c', script, str(marker), 'exit' if leader_exits else 'wait',
                           'separate' if separate_group else 'anchor'],
                  'continuing': False, 'monotonic_deadline': time.monotonic() + timeout}
        owner = subprocess.Popen([sys.executable, str(REPO_ROOT / 'tools' / 'execution_supervisor.py'),
                                  'supervise'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        worker = None
        worker_identity = anchor_identity = None
        known_processes = {}
        try:
            owner.stdin.write(json.dumps(config).encode())
            owner.stdin.close()
            end = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < end:
                time.sleep(.02)
            self.assertTrue(marker.exists(), 'forking workload did not start')
            worker = json.loads(marker.read_text())
            worker_identity = execution_supervisor.identity(worker['pid'])
            anchor_identity = (hr.load_record(path) or {}).get('process_identity')
            members = execution_supervisor.session_members(worker['sid'])
            self.assertIsNotNone(members)
            known_processes = {pid: execution_supervisor.identity(pid) for pid, _, _ in members}
            known_processes[worker['pid']] = worker_identity
            known_processes[worker['sid']] = anchor_identity
            if separate_group:
                self.assertNotEqual(worker['pgid'], worker['sid'], 'worker must exercise another group in the session')
            else:
                self.assertEqual(worker['pgid'], worker['sid'])
            if kill_anchor:
                self.assertIsNotNone(known_processes.get(worker['leader_pid']))
                self.assertIsNotNone(worker_identity)
                os.kill(worker['sid'], 9)
            owner.wait(timeout=12)
            final = hr.load_record(path)
            if kill_anchor:
                self.assertIn(final['status'], {'interrupted', 'launch_uncertain'})
                members = execution_supervisor.session_members(worker['sid'])
                if final['status'] == 'interrupted':
                    self.assertEqual(members, [])
                else:
                    self.assertTrue(members)
                return
            if sys.platform == 'darwin' and separate_group:
                # macOS has no atomic per-process handle: leave a visible
                # barrier instead of signaling an unpinned secondary group.
                self.assertEqual(final['status'], 'launch_uncertain')
                self.assertIsNotNone(worker_identity)
                self.assertIsNotNone(anchor_identity)
                self.assertTrue(any(entry[0] == worker['pid'] for entry in
                                    execution_supervisor.session_members(worker['sid'])))
                self.assertIn(str(path), {entry['path'] for entry in hr.global_execution_barriers(self.state)})
                return
            self.assertEqual(final['status'], 'exited' if leader_exits else 'cancelled')
            if not leader_exits:
                self.assertEqual(final['stop_reason'], hr.TIME_LIMIT_CODE)
            self.assertEqual(execution_supervisor.session_members(worker['sid']), [])
            self.assertFalse(any(entry[0] == worker['pid'] for entry in
                                 execution_supervisor.session_members(worker['sid'])))
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait()
            self._kill_known_fixture_processes(known_processes)
            if worker:
                end = time.monotonic() + 10
                while execution_supervisor.session_members(worker['sid']) != [] and time.monotonic() < end:
                    time.sleep(.05)
                self.assertEqual(execution_supervisor.session_members(worker['sid']), [])

    @staticmethod
    def _kill_known_fixture_processes(processes):
        """Kill only captured fixture processes that still have the same birth identity."""
        import execution_supervisor
        for pid, token in processes.items():
            if token and execution_supervisor.same_process(pid, token):
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass

    def test_fixture_cleanup_signals_only_captured_live_identities(self):
        import execution_supervisor
        with unittest.mock.patch.object(execution_supervisor, 'same_process',
                                        side_effect=lambda pid, token: pid == 123), \
             unittest.mock.patch.object(os, 'kill') as kill:
            self._kill_known_fixture_processes({123: 'known', 124: 'reused', 125: None})
        kill.assert_called_once_with(123, 9)

    def test_killed_anchor_with_surviving_worker_keeps_uncertainty_barrier(self):
        self._forking_session(False, kill_anchor=True)

    def test_deadline_stops_term_ignoring_descendant_in_another_group(self):
        self._forking_session(False)

    def test_normal_workload_exit_stops_term_ignoring_descendant(self):
        self._forking_session(True)

    def test_confirmed_cleanup_preserves_a_racing_watchdog_deadline(self):
        import execution_supervisor as supervisor
        marker = self.state / 'deadline-race-worker.json'
        marker.parent.mkdir(parents=True, exist_ok=True)
        script = """import json, os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pid = os.fork()
if pid == 0:
    with open(sys.argv[1] + '.tmp', 'w') as out:
        json.dump({'pid': os.getpid(), 'sid': os.getsid(0)}, out)
    os.replace(sys.argv[1] + '.tmp', sys.argv[1])
while True: time.sleep(1)
"""
        anchor = subprocess.Popen([sys.executable, '-c', script, str(marker)], start_new_session=True)
        worker = worker_token = None
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(marker.exists())
            worker = json.loads(marker.read_text())
            token = supervisor.identity(anchor.pid)
            worker_token = supervisor.identity(worker['pid'])
            self.assertIsNotNone(token)
            self.assertIsNotNone(worker_token)
            now = time.time()
            record = {'status': 'launch_uncertain', 'stop_reason': hr.TIME_LIMIT_CODE, 'pid': anchor.pid,
                      'process_identity': token, 'session_dir': str(self.state), 'session_id': 'race', 'run_id': None,
                      'max_duration_seconds': 4, 'deadline_epoch': now, 'deadline_at': hr._iso(now)}
            # The watchdog cannot prove the stop yet; the uncertainty barrier
            # and deadline must survive without treating it as a natural exit.
            self.assertTrue(supervisor.settle_confirmed_deadline(record, False))
            self.assertEqual((record['status'], record['stop_reason']), ('launch_uncertain', hr.TIME_LIMIT_CODE))
            self.assertTrue(any(p == worker['pid'] for p, _, _ in supervisor.session_members(anchor.pid)))
            # A competing supervisor then confirms the entire anchored session
            # stopped; preserve the deadline and terminalize the parent.
            self.assertTrue(supervisor.stop(anchor.pid, token))
            anchor.wait(timeout=5)
            self.assertEqual(supervisor.session_members(worker['sid']), [])
            self.assertTrue(supervisor.settle_confirmed_deadline(record, True))
            self.assertEqual((record['status'], record['stop_reason'], record['outcome']),
                             ('cancelled', hr.TIME_LIMIT_CODE, 'time_limit'))
            self.assertIsNone(record['pid'])
        finally:
            if worker and supervisor.same_process(worker['pid'], worker_token):
                os.kill(worker['pid'], 9)
            if anchor.poll() is None:
                anchor.kill()
                anchor.wait()

    def test_supervisor_finalizes_persisted_watchdog_uncertainty(self):
        import execution_supervisor as supervisor
        self.state.mkdir(parents=True, exist_ok=True)
        marker = self.state / 'interleaving-worker.json'
        path = self.state / 'executions' / 'interleaving' / 'record.json'
        now = time.time()
        hr.save_record(path, {'record_version': hr.RECORD_VERSION, 'status': 'launching', 'launches': 0,
                              'session_dir': str(self.state), 'session_id': 'interleaving', 'run_id': None,
                              'max_duration_seconds': 60, 'deadline_epoch': now + 60, 'deadline_at': hr._iso(now + 60)})
        workload = """import json, os, signal, sys, time
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(sys.argv[1] + '.tmp', 'w') as out:
        json.dump({'pid': os.getpid(), 'leader': os.getppid(), 'sid': os.getsid(0)}, out)
    os.replace(sys.argv[1] + '.tmp', sys.argv[1])
while True: time.sleep(1)
"""
        # Stand-in guard persists the first, unconfirmed deadline result before
        # ending the workload leader. The real supervisor must then stop the
        # TERM-ignoring descendant and settle that persisted status.
        fake_guard = """import json, os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import headless_run as hr
from pathlib import Path
ready, path, marker = int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
os.write(ready, b'R')
os.close(ready)
end = time.monotonic() + 10
while not os.path.exists(marker) and time.monotonic() < end: time.sleep(.02)
with open(marker) as src: info = json.load(src)
with hr.locked_record(path):
    record = hr.load_record(path)
    record.update(status='launch_uncertain', stop_reason=hr.TIME_LIMIT_CODE)
    hr.save_record(path, record)
os.kill(info['leader'], signal.SIGTERM)
"""
        original_popen = subprocess.Popen
        def launch(argv, *args, **kwargs):
            if isinstance(argv, list) and len(argv) > 2 and argv[1] == str(REPO_ROOT / 'tools' / 'execution_supervisor.py') and argv[2] == 'guard':
                argv = [sys.executable, '-c', fake_guard, str(REPO_ROOT / 'tools'), argv[4], str(path), str(marker)]
            return original_popen(argv, *args, **kwargs)
        config = {'path': str(path), 'log_path': str(self.state / 'interleaving.log'), 'cwd': str(self.target),
                  'argv': [sys.executable, '-c', workload, str(marker)], 'continuing': False,
                  'monotonic_deadline': time.monotonic() + 60}
        with unittest.mock.patch.object(supervisor.subprocess, 'Popen', side_effect=launch):
            supervisor.supervise(config)
        final = hr.load_record(path)
        info = json.loads(marker.read_text())
        self.assertEqual((final['status'], final['stop_reason']), ('cancelled', hr.TIME_LIMIT_CODE))
        self.assertEqual(supervisor.session_members(info['sid']), [])
        other = {'status': 'launch_uncertain', 'stop_reason': 'SUPERVISOR_LOST'}
        self.assertFalse(supervisor.settle_confirmed_deadline(other, True))
        self.assertEqual(other, {'status': 'launch_uncertain', 'stop_reason': 'SUPERVISOR_LOST'})

    def test_normal_exit_is_published_before_the_watchdog_is_released(self):
        """An observer that refreshes once the released watchdog is gone must see the terminal record.

        Releasing the watchdog before publishing left a window in which a concurrent
        status refresh read the departed watchdog as lost and persisted launch_uncertain
        for a workload that exited normally (seen as needs_reconciliation by the scheduler).
        """
        import execution_supervisor as supervisor
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / 'executions' / 'release-order' / 'record.json'
        at_release = self.state / 'record-at-watchdog-release.json'
        now = time.time()
        hr.save_record(path, {'record_version': hr.RECORD_VERSION, 'status': 'launching', 'launches': 0,
                              'session_dir': str(self.state), 'session_id': 'release-order', 'run_id': None,
                              'max_duration_seconds': 60, 'deadline_epoch': now + 60, 'deadline_at': hr._iso(now + 60)})
        # Stand-in guard: on release ('D') it snapshots the record exactly as the
        # supervisor left it at that instant, then exits like the real guard.
        fake_guard = """import json, os, sys
sys.path.insert(0, sys.argv[1])
import headless_run as hr
from pathlib import Path
fd, ready, path, out = int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4]), sys.argv[5]
os.write(ready, b'R')
os.close(ready)
if os.read(fd, 1) == b'D':
    with hr.locked_record(path):
        snapshot = hr.load_record(path)
    with open(out + '.tmp', 'w') as dst:
        json.dump(snapshot, dst)
    os.replace(out + '.tmp', out)
"""
        original_popen = subprocess.Popen
        guards = []
        def launch(argv, *args, **kwargs):
            if isinstance(argv, list) and len(argv) > 2 and argv[1] == str(REPO_ROOT / 'tools' / 'execution_supervisor.py') and argv[2] == 'guard':
                argv = [sys.executable, '-c', fake_guard, str(REPO_ROOT / 'tools'), argv[3], argv[4], str(path), str(at_release)]
                guards.append(original_popen(argv, *args, **kwargs))
                return guards[-1]
            return original_popen(argv, *args, **kwargs)
        config = {'path': str(path), 'log_path': str(self.state / 'release-order.log'), 'cwd': str(self.target),
                  'argv': [sys.executable, '-c', 'pass'], 'continuing': False,
                  'monotonic_deadline': time.monotonic() + 60}
        with unittest.mock.patch.object(supervisor.subprocess, 'Popen', side_effect=launch):
            self.assertEqual(supervisor.supervise(config), 0)
        self.assertEqual(len(guards), 1)
        self.assertIsNotNone(guards[0].poll(), 'the released watchdog has exited')
        self.assertTrue(at_release.exists(), 'the watchdog was released with D, not abandoned')
        released = json.loads(at_release.read_text())
        self.assertEqual((released['status'], released['pid'], released['exit_code']), ('exited', None, 0))
        # The observer's view in that window: the watchdog is gone and the supervisor
        # (this process) is alive. The published terminal record must stand.
        observed = hr.refresh(dict(released))
        self.assertEqual((observed['status'], observed.get('stop_reason')), ('exited', None))
        self.assertEqual(hr.load_record(path)['status'], 'exited')

    def test_deadline_stop_is_settled_by_the_watchdog_before_publication(self):
        """A workload ended by the watchdog's deadline stays a time limit, even when the supervisor reaches the lock first."""
        import execution_supervisor as supervisor
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / 'executions' / 'deadline-order' / 'record.json'
        now = time.time()
        hr.save_record(path, {'record_version': hr.RECORD_VERSION, 'status': 'launching', 'launches': 0,
                              'session_dir': str(self.state), 'session_id': 'deadline-order', 'run_id': None,
                              'max_duration_seconds': 1, 'deadline_epoch': now + 1, 'deadline_at': hr._iso(now + 1)})
        # The real guard, slowed between stopping the session and taking the record lock:
        # the supervisor then observes the workload's exit and confirms the stop first.
        slow_guard = """import sys, time
sys.path.insert(0, sys.argv[1])
import execution_supervisor as s
from pathlib import Path
real_stop = s.stop
def stop(*args, **kwargs):
    stopped = real_stop(*args, **kwargs)
    time.sleep(.5)
    return stopped
s.stop = stop
sys.exit(s.guard(int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5],
                 float(sys.argv[6]) if sys.argv[6] else None, Path(sys.argv[7])))
"""
        original_popen = subprocess.Popen
        def launch(argv, *args, **kwargs):
            if isinstance(argv, list) and len(argv) > 2 and argv[1] == str(REPO_ROOT / 'tools' / 'execution_supervisor.py') and argv[2] == 'guard':
                argv = [sys.executable, '-c', slow_guard, str(REPO_ROOT / 'tools'), *argv[3:]]
            return original_popen(argv, *args, **kwargs)
        config = {'path': str(path), 'log_path': str(self.state / 'deadline-order.log'), 'cwd': str(self.target),
                  'argv': [sys.executable, '-c', 'import time; time.sleep(60)'], 'continuing': False,
                  'monotonic_deadline': time.monotonic() + 1}
        with unittest.mock.patch.object(supervisor.subprocess, 'Popen', side_effect=launch):
            supervisor.supervise(config)
        final = hr.load_record(path)
        self.assertEqual((final['status'], final['stop_reason'], final.get('outcome')),
                         ('cancelled', hr.TIME_LIMIT_CODE, 'time_limit'))
        self.assertIsNone(final['pid'])

    def test_deadline_stops_term_ignoring_descendant_in_anchor_group(self):
        self._forking_session(False, separate_group=False)

    def test_normal_exit_stops_term_ignoring_descendant_in_anchor_group(self):
        self._forking_session(True, separate_group=False)

    def test_session_inspection_refuses_own_session_and_unknown_access(self):
        import execution_supervisor
        self.assertIsNone(execution_supervisor.session_members(os.getsid(0)))
        listing = subprocess.CompletedProcess([], 0, '999999 S\n', '')
        with unittest.mock.patch.object(execution_supervisor.subprocess, 'run', return_value=listing), \
             unittest.mock.patch.object(execution_supervisor.os, 'getsid', side_effect=[1, PermissionError()]):
            self.assertIsNone(execution_supervisor.session_members(2))
        with unittest.mock.patch.object(execution_supervisor, 'session_members', return_value=None), \
             unittest.mock.patch.object(execution_supervisor.os, 'killpg') as killpg:
            self.assertFalse(execution_supervisor.stop(123, 'unknown'))
            killpg.assert_not_called()

    def test_empty_listing_does_not_clear_a_live_anchor(self):
        import execution_supervisor
        with unittest.mock.patch.object(execution_supervisor, 'session_members', return_value=[]), \
             unittest.mock.patch.object(execution_supervisor, 'identity', return_value='expected'), \
             unittest.mock.patch.object(execution_supervisor.os, 'kill', return_value=None), \
             unittest.mock.patch.object(run_lease, '_proc_stat', return_value=['S']):
            self.assertFalse(execution_supervisor.stop(123, 'expected'))

    def test_macos_zombie_without_libproc_identity_is_confirmed_dead(self):
        import execution_supervisor
        zombie = subprocess.CompletedProcess([], 0, 'Z\n', '')
        alive = subprocess.CompletedProcess([], 0, 'S\n', '')
        unreadable = subprocess.CompletedProcess([], 1, '', 'unavailable')
        with unittest.mock.patch.object(execution_supervisor.sys, 'platform', 'darwin'), \
             unittest.mock.patch.object(execution_supervisor, 'session_members', return_value=[]), \
             unittest.mock.patch.object(execution_supervisor, 'identity', return_value=None), \
             unittest.mock.patch.object(execution_supervisor.os, 'kill', return_value=None), \
             unittest.mock.patch.object(run_lease, '_proc_stat', return_value=None), \
             unittest.mock.patch.object(execution_supervisor.subprocess, 'run', side_effect=[zombie, alive, unreadable]):
            self.assertTrue(execution_supervisor.stop(123, 'expected'))
            self.assertFalse(execution_supervisor.stop(123, 'expected'))
            self.assertFalse(execution_supervisor.stop(123, 'expected'))

    def test_macos_cleanup_handles_live_to_zombie_anchor_transition(self):
        import execution_supervisor
        anchor = subprocess.Popen([sys.executable, '-c',
                                   'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                                   'print("ready", flush=True); time.sleep(30)'],
                                  stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(anchor.stdout.close)
        self.assertEqual(anchor.stdout.readline().strip(), 'ready')
        def mac_identity(pid):
            probe = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True)
            return 'birth' if probe.returncode == 0 and not probe.stdout.strip().startswith('Z') else None
        try:
            with unittest.mock.patch.object(execution_supervisor.sys, 'platform', 'darwin'), \
                 unittest.mock.patch.object(execution_supervisor, 'identity', side_effect=mac_identity), \
                 unittest.mock.patch.object(run_lease, '_proc_stat', return_value=None):
                self.assertTrue(execution_supervisor.stop(anchor.pid, 'birth', grace=0))
            self.assertLess(anchor.wait(timeout=5), 0)
        finally:
            if anchor.poll() is None:
                os.killpg(anchor.pid, 9)
                anchor.wait()

    def test_macos_secondary_group_fails_closed_without_signalling(self):
        import execution_supervisor
        members = [(123, 123, 'S'), (124, 124, 'S')]
        with unittest.mock.patch.object(execution_supervisor.sys, 'platform', 'darwin'), \
             unittest.mock.patch.object(execution_supervisor, 'session_members', return_value=members), \
             unittest.mock.patch.object(execution_supervisor, 'same_process', return_value=True), \
             unittest.mock.patch.object(execution_supervisor.os, 'killpg') as killpg:
            self.assertFalse(execution_supervisor.stop(123, 'expected', grace=0))
            killpg.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux pidfd capability')
    def test_libc_pidfd_fallback_stops_real_session_without_python_wrappers(self):
        import execution_supervisor
        anchor = subprocess.Popen([sys.executable, '-c',
                                   'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                                   'print("ready", flush=True); time.sleep(30)'],
                                  stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(anchor.stdout.close)
        self.assertEqual(anchor.stdout.readline().strip(), 'ready')
        token = execution_supervisor.identity(anchor.pid)
        try:
            with unittest.mock.patch.object(execution_supervisor.os, 'pidfd_open', None, create=True), \
                 unittest.mock.patch.object(execution_supervisor.signal, 'pidfd_send_signal', None, create=True):
                execution_supervisor.require_linux_pidfd()
                self.assertTrue(execution_supervisor.stop(anchor.pid, token, grace=0))
            self.assertLess(anchor.wait(timeout=5), 0)
            self.assertEqual(execution_supervisor.session_members(anchor.pid), [])
        finally:
            if anchor.poll() is None:
                os.killpg(anchor.pid, 9)
                anchor.wait()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux pidfd capability')
    def test_missing_pidfd_capability_refuses_before_workload_spawn(self):
        import execution_supervisor
        path = self.state / 'no-pidfd.json'
        hr.save_record(path, {'record_version': hr.RECORD_VERSION, 'status': 'launching', 'launches': 0})
        with unittest.mock.patch.object(execution_supervisor, 'require_linux_pidfd', side_effect=OSError('unavailable')), \
             unittest.mock.patch.object(execution_supervisor.subprocess, 'Popen') as spawn:
            self.assertEqual(execution_supervisor.supervise({'path': str(path)}), 1)
        spawn.assert_not_called()
        record = hr.load_record(path)
        self.assertEqual(record['status'], 'interrupted')
        self.assertEqual(record['stop_reason'], 'PIDFD_UNAVAILABLE')
        self.assertEqual(record['outcome'], 'supervision_unavailable')
        self.assertIsNone(record['pid'])

    def test_global_barrier_scans_records_and_fails_closed_on_corruption(self):
        directory = self.state / 'executions' / 'other-repository'
        directory.mkdir(parents=True)
        hr.save_record(directory / 'uncertain.json', {'record_version': 1, 'status': 'launching',
                                                      'execution_id': 'u', 'launches': 0})
        hr.save_record(directory / 'old.json', {'record_version': 1, 'status': 'interrupted',
                                                'execution_id': 'old'})
        hr.save_record(directory / 'resolved.json', {'record_version': 1, 'status': 'interrupted',
                                                     'execution_id': 'done', 'supervision_version': 1})
        (directory / 'corrupt.json').write_text('{')
        barriers = hr.global_execution_barriers(self.state)
        self.assertEqual({item['status'] for item in barriers}, {'launching', 'interrupted', 'unreadable'})
        self.assertNotIn('done', {item['execution_id'] for item in barriers})

    def test_global_launch_lock_makes_scan_and_intent_atomic(self):
        results, failures = [], []
        threads_start = threading.Barrier(2)
        os.environ['FAKE_PI_BEHAVIOR'] = 'hang'

        def launch(execution_id):
            def admission():
                if hr.global_execution_barriers():
                    raise hr.HeadlessError('GLOBAL_BUSY', 'another launch owns the slot')
            threads_start.wait()
            try:
                results.append(hr.start(target=self.target, explicit_repo='acme/target', execution_id=execution_id,
                                        objective='Inspect the repository and report', pi_executable=str(self.pi),
                                        wait=False, before_spawn=admission))
            except hr.HeadlessError as exc:
                failures.append(exc.code)

        threads = [threading.Thread(target=launch, args=(f'parallel-{i}',)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        try:
            self.assertEqual(failures, ['GLOBAL_BUSY'])
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]['status'], 'launched')
        finally:
            for result in results:
                ExecutionTimeLimitTest.reap(result['pid'])

    def test_repeated_resumes_keep_one_original_deadline(self):
        first = self.start(behavior='crash', max_duration_seconds=60)
        second = self.start(behavior='crash', resume=True, takeover=True)
        self.assertEqual(second['deadline_epoch'], first['deadline_epoch'])
        third = self.start(behavior='hang', wait=False, resume=True, takeover=True)
        self.addCleanup(ExecutionTimeLimitTest.reap, third['pid'])
        self.assertEqual(third['deadline_epoch'], first['deadline_epoch'])
        self.assertEqual(third['max_duration_seconds'], 60)
        self.assertEqual(third['launches'], 3)

    def test_launch_brief_contains_checked_paths_and_preserves_guards(self):
        import launch_brief
        brief = launch_brief.create(worktree=self.target, repository='acme/target',
                                    common_dir=session_scope.common_dir(self.target),
                                    session_id='123', executable=str(self.pi), python=sys.executable,
                                    mutation_permissions=[])
        self.assertTrue(brief.startswith('PICO_LAUNCH_BRIEF_V1\n'))
        snapshot = json.loads(brief.splitlines()[1])
        self.assertEqual(snapshot['runtime_executable'], str(self.pi))
        self.assertEqual(snapshot['base_commit_observed'], git('-C', str(self.target), 'rev-parse', 'HEAD'))
        self.assertTrue(Path(snapshot['publication_tool']).is_file())
        self.assertIn('route_task', brief)
        self.assertIn('independent review', brief)
        self.assertIn('integrate_begin', brief)
        self.assertIn('not authorization', brief)

if __name__ == "__main__":
    unittest.main()
