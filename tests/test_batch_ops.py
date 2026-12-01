"""Operational reliability of delivery batches: profiles, `batch doctor`, launch-slot blockers, execution-record
reconciliation, persistent materialization errors, test-state isolation and explicit merge consent.

Each class reproduces a failure observed in the 2026-11-30 live pilot
(docs/audits/backlog-to-batch-live-pilot-2026-11-30.md), deterministically and offline.
"""
import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import batch_ops as ops  # noqa: E402
import batch_planner as planner  # noqa: E402
import headless_run as hr  # noqa: E402
from test_batch_planner import PlannerBase, issue_entry  # noqa: E402
from test_delivery_batch import QUEUE, REPO, BatchBase, batch, disp, policy  # noqa: E402

HEAD = "a" * 40


def record(execution_id, status, **extra):
    return {"record_version": hr.RECORD_VERSION, "execution_id": execution_id, "status": status, "repository": REPO, **extra}


def write(state: Path, key: str, name: str, content, age: int = 3600) -> Path:
    """A record last written `age` seconds ago (historical by default)."""
    path = state / "executions" / key / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))
    return path


class Registry(unittest.TestCase):
    """A runtime state directory shaped like the pilot's: many unreadable records, two interrupted legacy ones."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.corrupt = write(self.state, "git-7d5d1a956bb0", "w--t1", "{not json")
        self.unknown = write(self.state, "git-780f431ec7a0", "w--t1", {"record_version": hr.RECORD_VERSION, "run_id": None})
        self.legacy = write(self.state, "oratlas-111111111111", "issue-old1", record("issue-old1", "interrupted"))
        self.finished = write(self.state, "tool-222222222222", "issue-done", record("issue-done", "exited", supervision_version=1))
        self.live = write(self.state, "tool-222222222222", "issue-live",
                          record("issue-live", "launched", pid=os.getpid(), supervision_version=1))


class BlockerReportingTest(Registry):
    def test_barriers_name_the_execution_the_kind_and_the_reason(self):
        found = {b["path"]: b for b in hr.describe_barriers(self.state)}
        self.assertEqual(set(found), {str(self.corrupt), str(self.unknown), str(self.legacy), str(self.live)})
        self.assertEqual((found[str(self.corrupt)]["category"], found[str(self.corrupt)]["execution_id"]), ("unreadable", "w--t1"))
        self.assertEqual(found[str(self.unknown)]["category"], "unreadable")
        self.assertEqual((found[str(self.legacy)]["category"], found[str(self.legacy)]["execution_id"]),
                         ("legacy_interrupted", "issue-old1"))
        self.assertEqual((found[str(self.live)]["category"], found[str(self.live)]["status"]), ("active", "launched"))
        self.assertTrue(all(b["reason"] and b["repository_key"] for b in found.values()))
        self.assertEqual(hr.describe_barriers(self.state, exclude=self.live), [b for b in hr.describe_barriers(self.state)
                                                                               if b["path"] != str(self.live)])
        self.assertEqual(hr.global_execution_barriers(self.state), [  # the existing contract is unchanged
            {"path": b["path"], "status": b["status"], "execution_id": e} for b, e in
            ((b, None if b["category"] == "unreadable" else b["execution_id"]) for b in hr.describe_barriers(self.state))])

    def test_refused_launch_carries_the_blockers_in_its_error(self):
        with patch.dict(os.environ, {"PI_ORCHESTRATOR_STATE_DIR": str(self.state)}):
            blockers = hr.describe_barriers(exclude=self.state / "executions" / "x" / "new.json")
            error = hr.HeadlessError("EXECUTION_GLOBAL_BARRIER", "held", blockers=blockers, blocker_count=len(blockers))
        self.assertEqual({b["execution_id"] for b in error.facts["blockers"]}, {"w--t1", "issue-old1", "issue-live"})
        self.assertEqual(error.facts["blocker_count"], 4)


class DispatcherAdmissionTest(BatchBase):
    """Pilot: the first task stayed `dispatched` / `approved` with no execution record and no reason shown."""

    BLOCKERS = [{"execution_id": "w--t1", "status": "unreadable", "category": "unreadable", "reason": "r",
                 "repository_key": "git-7d5d1a956bb0", "path": "/state/executions/git-7d5d1a956bb0/w--t1.json"},
                {"execution_id": "issue-old1", "status": "interrupted", "category": "legacy_interrupted", "reason": "r",
                 "repository_key": "oratlas-1", "path": "/state/executions/oratlas-1/issue-old1.json"}]

    def block(self, blocked=True):
        real = self.world.pico

        def pico(cfg, row, action, objective=""):
            if action == "start" and self.blocked:
                return {"ok": False, "error_code": "EXECUTION_GLOBAL_BARRIER", "error": "held", "blockers": self.BLOCKERS,
                        "blocker_count": 2, "state_dir": "/state"}
            return real(cfg, row, action, objective)
        self.blocked = blocked
        patcher = patch.object(disp, "pico_action", side_effect=pico)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_blocked_launch_is_persisted_with_the_blocking_execution_identifiers(self):
        self.block()
        batch_id = self.authorize(issues=(1,), depends={})
        self.tick(3)
        self.assertEqual(self.world.started, [])
        row = self.db.execute("SELECT state FROM approvals WHERE number=1").fetchone()
        self.assertEqual(row["state"], "approved")  # the approval is kept: nothing was launched or consumed
        block = disp.admission_blocks(self.db)[1]
        self.assertEqual(block["code"], "EXECUTION_GLOBAL_BARRIER")
        self.assertIn("w--t1 (unreadable)", block["detail"])
        self.assertIn("issue-old1 (legacy_interrupted)", block["detail"])
        self.assertIn("pico batch executions", block["detail"])
        self.assertEqual([b["execution_id"] for b in block["blockers"]], ["w--t1", "issue-old1"])
        entry = self.entries(batch_id)[1]
        self.assertEqual(entry["state"], "dispatched")
        self.assertIn("waiting: EXECUTION_GLOBAL_BARRIER", entry["reason"])
        self.assertIn("w--t1", batch.report(self.db, batch_id)["entries"][0]["reason"])
        events = [json.loads(line) for line in (Path(self.tmp.name) / "activity.jsonl").read_text().splitlines()]
        blocked = [e for e in events if e["title"].startswith("Launch blocked")]
        self.assertEqual(len(blocked), 1)  # reported once, not once per poll
        self.assertIn("issue-old1", blocked[0]["summary"])

    def test_block_clears_when_the_slot_is_free_and_the_batch_proceeds(self):
        self.block()
        batch_id = self.authorize(issues=(1,), depends={})
        self.tick(2)
        self.assertIn(1, disp.admission_blocks(self.db))
        self.blocked = False  # the operator reconciled the records
        self.run_until_final(batch_id)
        self.assertEqual((self.state(batch_id), disp.admission_blocks(self.db), len(self.world.started)), ("finished", {}, 1))

    def test_block_is_forgotten_when_the_task_stops_waiting_and_cancel_withdraws_the_unlaunched_approval(self):
        self.block()
        batch_id = self.authorize(issues=(1,), depends={})
        self.tick(2)
        batch.cancel(self.cfg, self.db, batch_id)
        self.assertIsNone(self.db.execute("SELECT 1 FROM approvals WHERE number=1").fetchone())  # it can no longer launch
        self.blocked = False
        self.tick(3)
        self.assertEqual((self.world.started, disp.admission_blocks(self.db)), ([], {}))
        self.setUp()
        self.block()
        self.authorize(issues=(1,), depends={})
        self.tick(2)
        self.world.issues[1]["title"] = "Edited after approval"
        self.tick(2)
        self.assertEqual((self.db.execute("SELECT state FROM approvals WHERE number=1").fetchone()["state"],
                          disp.admission_blocks(self.db)), ("stale", {}))

    def test_waiting_reason_leaves_the_entry_once_it_launches(self):
        self.block()
        batch_id = self.authorize(issues=(1,), depends={})
        self.tick(2)
        self.assertIn("waiting", self.entries(batch_id)[1]["reason"])
        self.blocked = False
        self.tick()
        self.assertEqual(len(self.world.started), 1)
        self.world.hold.add(self.world.started[0][1])  # keep it running
        self.tick()
        entry = self.entries(batch_id)[1]
        self.assertEqual((entry["state"], entry["reason"]), ("dispatched", "dispatched by the batch"))

    def test_waiting_for_a_running_execution_is_not_an_error_event(self):
        self.BLOCKERS = [{"execution_id": "issue-live", "status": "launched", "category": "active", "reason": "r",
                          "repository_key": "tool-2", "path": "/state/executions/tool-2/issue-live.json"}]
        self.block()
        self.authorize(issues=(1,), depends={})
        self.tick(2)
        self.assertIn("issue-live (active)", disp.admission_blocks(self.db)[1]["detail"])  # still visible in status
        log = Path(self.tmp.name) / "activity.jsonl"
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.assertEqual([e for e in events if e["title"].startswith("Launch blocked")], [])
        self.blocked = False
        with patch.object(disp, "pico_action", side_effect=lambda *a, **k: {"error_code": "EXECUTION_GLOBAL_BARRIER", "blockers": "x"}):
            self.tick()  # a malformed blocker list never stops the poll

    def test_other_launch_refusals_are_not_reported_as_admission_blocks(self):
        self.block(False)
        self.authorize(issues=(1,), depends={})
        self.tick(2)
        self.assertEqual(disp.admission_blocks(self.db), {})


class ReconciliationTest(Registry):
    def test_inventory_lists_every_record_and_what_blocks(self):
        entries = {f"{e['repository_key']}/{Path(e['path']).name}": e for e in ops.inventory(self.state)}
        self.assertEqual(len(entries), 5)
        self.assertEqual({k for k, e in entries.items() if e["blocking"]},
                         {"git-7d5d1a956bb0/w--t1.json", "git-780f431ec7a0/w--t1.json", "oratlas-111111111111/issue-old1.json",
                          "tool-222222222222/issue-live.json"})
        self.assertEqual((entries["tool-222222222222/issue-done.json"]["blocking"], entries["tool-222222222222/issue-done.json"]["status"]),
                         (False, "exited"))
        self.assertIs(entries["tool-222222222222/issue-live.json"]["process_alive"], True)
        self.assertIsNone(entries["git-7d5d1a956bb0/w--t1.json"]["process_alive"])
        self.assertIs(entries["oratlas-111111111111/issue-old1.json"]["process_alive"], False)
        stray = write(self.state, ".hidden", "odd", "{")  # anything the barrier counts is listed, dot-directories included
        self.assertIn(str(stray), {e["path"] for e in ops.inventory(self.state) if e["blocking"]})
        stray.unlink()
        text = ops.render_inventory(list(entries.values()), str(self.state))
        self.assertIn("4 hold the global launch slot", text)
        self.assertIn("never deleted", text)
        before = sorted(p.read_bytes() for p in self.state.rglob("*.json"))
        ops.inventory(self.state)
        self.assertEqual(sorted(p.read_bytes() for p in self.state.rglob("*.json")), before)  # read-only

    def quarantine(self, selector, answer=None):
        return ops.quarantine(self.state, selector, lambda entry, phrase: phrase if answer is None else answer, actor="terminal:test")

    def refused(self, code, selector, answer=None):
        with self.assertRaises(ops.OpsError) as raised:
            self.quarantine(selector, answer)
        self.assertEqual(raised.exception.code, code, raised.exception)

    def test_one_named_dead_record_is_moved_aside_and_nothing_is_deleted(self):
        content = self.corrupt.read_bytes()
        receipt = self.quarantine("git-7d5d1a956bb0/w--t1.json")
        moved = Path(receipt["to"])
        self.assertFalse(self.corrupt.exists())
        self.assertEqual(moved.read_bytes(), content)  # preserved byte for byte
        self.assertIn(".quarantine", moved.parts)
        self.assertEqual((receipt["action"], receipt["actor"], receipt["category"]), ("quarantined", "terminal:test", "unreadable"))
        log = [json.loads(line) for line in (self.state / "executions" / ".quarantine" / "log.jsonl").read_text().splitlines()]
        self.assertEqual(log, [receipt])
        remaining = {b["path"] for b in hr.describe_barriers(self.state)}
        self.assertEqual(remaining, {str(self.unknown), str(self.legacy), str(self.live)})  # only the named record left the registry
        self.assertTrue(self.finished.exists())
        self.assertEqual(len(ops.inventory(self.state)), 4)  # the quarantine is not part of the registry

    def test_live_unrelated_ambiguous_and_unconfirmed_records_are_refused(self):
        self.refused("EXECUTION_ACTIVE", "tool-222222222222/issue-live.json")       # a live process is never set aside
        self.refused("EXECUTION_NOT_BLOCKING", "tool-222222222222/issue-done.json")  # history is left alone
        self.refused("EXECUTION_NOT_FOUND", "w--t1.json")                            # two records share the name
        self.refused("EXECUTION_NOT_FOUND", "../../etc/passwd")
        self.refused("EXECUTION_RECONCILE_CANCELLED", str(self.legacy), answer="yes")
        self.assertEqual(len(hr.describe_barriers(self.state)), 4)
        self.assertFalse((self.state / "executions" / ".quarantine").exists())
        with patch.object(os, "kill") as kill:
            self.quarantine(str(self.legacy))
        self.assertEqual([c for c in kill.call_args_list if c.args[1] != 0], [])  # only liveness probes (signal 0), never a signal

    def test_an_execution_that_may_be_starting_or_is_supervised_is_never_set_aside(self):
        me = os.getpid()
        cases = {
            "starting": (record("starting", "launching"), 5),                                        # written seconds ago
            "supervised": (record("supervised", "launched", pid=2 ** 22 - 3, supervisor_pid=me, supervision_version=1), 3600),
            "watched": (record("watched", "interrupted", pid=None, watchdog_pid=me), 3600),
            "newer": ({"record_version": hr.RECORD_VERSION + 1, "status": "launched", "pid": me}, 3600),  # another runtime's record
        }
        for name, (content, age) in cases.items():
            write(self.state, "tool-222222222222", name, content, age=age)
        entries = {Path(e["path"]).stem: e for e in ops.inventory(self.state)}
        self.assertIsNone(entries["starting"]["process_alive"])   # unknown, not "no live process"
        self.assertTrue(entries["starting"]["recent"])
        for name in ("supervised", "watched", "newer"):
            self.assertIs(entries[name]["process_alive"], True, name)
        for name in cases:
            self.refused("EXECUTION_ACTIVE", f"tool-222222222222/{name}.json")
        odd = write(self.state, "tool-222222222222", "odd-pid", record("odd-pid", "launched", pid="123"))
        self.assertIsNone(next(e for e in ops.inventory(self.state) if e["path"] == str(odd))["process_alive"])
        self.assertFalse((self.state / "executions" / ".quarantine").exists())

    def test_nothing_moves_if_the_record_changes_or_is_locked_while_confirming(self):
        def launches_meanwhile(entry, phrase):
            self.legacy.write_text(json.dumps(record("issue-old1", "launched", pid=os.getpid(), supervision_version=1)))
            return phrase
        with self.assertRaises(ops.OpsError) as raised:
            ops.quarantine(self.state, str(self.legacy), launches_meanwhile, actor="t")
        self.assertEqual(raised.exception.code, "EXECUTION_ACTIVE")
        self.assertTrue(self.legacy.exists())

        def edited_meanwhile(entry, phrase):
            self.corrupt.write_text("{still not json")
            stamp = self.corrupt.stat().st_mtime - 3600
            os.utime(self.corrupt, (stamp, stamp))
            return phrase
        with self.assertRaises(ops.OpsError) as raised:
            ops.quarantine(self.state, str(self.corrupt), edited_meanwhile, actor="t")
        self.assertIn("changed while you were confirming", raised.exception.detail)
        import fcntl
        with open(self.unknown.with_name(self.unknown.name + ".lock"), "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.refused("EXECUTION_ACTIVE", str(self.unknown))
        self.assertTrue(self.unknown.exists() and self.corrupt.exists())

    def test_the_records_lock_file_stays_and_quarantine_folders_are_private(self):
        lock = self.corrupt.with_name(self.corrupt.name + ".lock")
        lock.write_text("")
        receipt = self.quarantine(str(self.corrupt))
        self.assertTrue(lock.exists())  # every process keeps locking the same file
        for folder in (Path(receipt["to"]).parent, Path(receipt["to"]).parent.parent, self.state / "executions" / ".quarantine"):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700, folder)

    def test_confirmation_phrase_states_what_the_operator_asserts(self):
        entry = next(e for e in ops.inventory(self.state) if e["path"] == str(self.legacy))
        self.assertEqual(ops.quarantine_phrase(entry), "no process is running for oratlas-111111111111/issue-old1.json")


class ProfileTest(unittest.TestCase):
    """Pilot: a new shell without the pilot environment read another database and reported a misleading status."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.file = self.root / "config" / "batch-profiles.json"
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.config = self.root / "pilot-dispatcher.json"
        self.config.write_text(json.dumps({"queue_repository": QUEUE, "targets": {REPO: str(self.checkout)},
                                           "state_path": str(self.root / "pilot.sqlite3")}))
        self.state = self.root / "pilot-state"

    def save(self, answer=None, repository=REPO, config=None):
        entry = ops.proposed_profile(repository, self.checkout, config or self.config, self.state)
        return ops.save_profile(entry, lambda e, digest: digest if answer is None else answer, path=self.file)

    def resolve(self, **kwargs):
        kwargs.setdefault("env", {})
        return ops.resolve(REPO, flag_config=kwargs.pop("flag_config", None), flag_state=kwargs.pop("flag_state", None),
                           path=self.file, **kwargs)

    def refused(self, code, call, *args, **kwargs):
        with self.assertRaises(ops.OpsError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.code, code, raised.exception)
        return raised.exception

    def test_profile_binds_configuration_state_and_identity_from_any_shell(self):
        saved = self.save()
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o600)
        self.assertEqual((saved["repository"], saved["queue"], saved["dispatcher_state"]), (REPO, QUEUE, str(self.root / "pilot.sqlite3")))
        resolved = self.resolve()  # a bare shell: no flag, no environment
        self.assertEqual((resolved["dispatcher_config"], resolved["state_dir"], resolved["source"]),
                         (str(self.config.resolve()), str(self.state.resolve()),
                          {"dispatcher_config": "profile", "state_dir": "profile"}))
        launcher = self.resolve(env={"XDG_STATE_HOME": str(self.root / "xdg-state"),  # what `pico` exports by default
                                     "PI_ORCHESTRATOR_STATE_DIR": str(self.root / "xdg-state" / "pi-coding-orchestrator")})
        self.assertEqual(launcher["state_dir"], str(self.state.resolve()))
        same = self.resolve(env={"PICO_DISPATCHER_CONFIG": str(self.config), "PI_ORCHESTRATOR_STATE_DIR": str(self.state)})
        self.assertEqual(same["dispatcher_config"], resolved["dispatcher_config"])

    def test_another_database_or_state_directory_is_refused_not_silently_used(self):
        self.save()
        other = self.root / "other.json"
        other.write_text(self.config.read_text())
        for kwargs in ({"env": {"PICO_DISPATCHER_CONFIG": str(other)}}, {"flag_config": other},
                       {"env": {"PI_ORCHESTRATOR_STATE_DIR": str(self.root / "shared-state")}},
                       {"flag_state": self.root / "shared-state"}):
            with self.subTest(kwargs=kwargs):
                error = self.refused("PROFILE_MISMATCH", self.resolve, **kwargs)
                self.assertIn("Nothing was read from the other location", error.detail)

    def test_without_a_profile_the_source_of_each_path_is_reported(self):
        resolved = self.resolve(env={"PICO_DISPATCHER_CONFIG": "/etc/d.json"}, flag_state=self.state)
        self.assertEqual((resolved["profile"], resolved["source"]), (None, {"dispatcher_config": "environment", "state_dir": "flag"}))
        self.assertIn("no trusted profile", ops.describe(resolved, None))
        nothing = self.resolve()
        self.assertEqual((nothing["dispatcher_config"], nothing["source"]["dispatcher_config"]), (None, "none"))

    def test_profile_needs_confirmation_a_matching_dispatcher_and_stays_untampered(self):
        self.refused("PROFILE_CANCELLED", self.save, answer="yes")
        self.assertFalse(self.file.exists())
        self.refused("PROFILE_INVALID", self.save, repository="acme/other")  # not a target of that dispatcher
        self.refused("PROFILE_INVALID", self.save, config=self.root / "missing.json")
        self.refused("PROFILE_INVALID", ops.proposed_profile, REPO, self.checkout, Path("relative.json"), self.state)
        self.save()
        data = json.loads(self.file.read_text())
        data["profiles"][REPO]["dispatcher_config"] = str(self.root / "other.json")
        self.file.write_text(json.dumps(data))
        self.refused("PROFILE_MISMATCH", self.resolve)  # edited after it was trusted
        self.file.unlink()
        self.save()
        data = json.loads(self.file.read_text())
        data["profiles"]["acme/other"] = data["profiles"][REPO]  # one repository's profile copied under another's name
        self.file.write_text(json.dumps(data))
        os.chmod(self.file, 0o600)
        self.refused("PROFILE_MISMATCH", ops.profile_for, "acme/other", self.file)
        cfg = disp.load_config(self.config)
        resolved = self.resolve()
        ops.verify_bound(resolved, cfg)
        self.refused("PROFILE_MISMATCH", ops.verify_bound, resolved, {**cfg, "state": self.root / "another.sqlite3"})  # state_path edited
        self.refused("PROFILE_MISMATCH", ops.verify_bound, resolved, {**cfg, "queue": "acme/other-queue"})
        os.chmod(self.file, 0o644)
        self.refused("PROFILE_UNTRUSTED", self.resolve)
        os.chmod(self.file, 0o600)
        self.file.write_text("{")
        self.refused("PROFILE_INVALID", self.resolve)
        self.file.unlink()
        self.save()
        self.assertTrue(ops.remove_profile(REPO, path=self.file))
        self.assertIsNone(ops.profile_for(REPO, self.file))


class FakeTarget:
    """GitHub as `batch doctor` reads it, for one healthy target; tests break one thing at a time."""

    def __init__(self):
        self.policy, self.protection, self.runs, self.push, self.label, self.calls = policy(), {
            "required_status_checks": {"contexts": ["test"]}, "required_pull_request_reviews": None}, ["test"], True, True, []
        self.rules, self.total_runs = [], None

    def __call__(self, kind, args):
        self.calls.append((kind, args))
        endpoint = args[-1]
        assert args[0] == "api" and "--method" not in args and "-X" not in args and "-f" not in args, f"doctor wrote: {args}"
        if kind == "queue":
            if endpoint == "user":
                return {"login": "pico-queue"}
            if endpoint == f"repos/{QUEUE}":
                return {"full_name": QUEUE, "private": True, "permissions": {"push": True}}
            if endpoint.endswith("/labels/pico:queued") and self.label:
                return {"name": "pico:queued"}
            raise disp.DispatcherError("GitHub operation failed (exit 1): Not Found (HTTP 404)")
        if endpoint == f"repos/{REPO}":
            return {"full_name": REPO, "default_branch": "main", "permissions": {"push": self.push}}
        if endpoint == f"repos/{REPO}/branches/main":
            return {"commit": {"sha": HEAD}}
        if endpoint.startswith(f"repos/{REPO}/contents/.pi/autonomy.yaml"):
            if self.policy is None:
                raise disp.DispatcherError("GitHub operation failed (exit 1): Not Found (HTTP 404)")
            text = yaml.safe_dump(self.policy)
            return {"type": "file", "encoding": "base64", "sha": "b" * 40, "content": base64.b64encode(text.encode()).decode()}
        if endpoint == f"repos/{REPO}/rules/branches/main":
            if isinstance(self.rules, Exception):
                raise self.rules
            return self.rules
        if endpoint == f"repos/{REPO}/branches/main/protection":
            if self.protection is None:
                raise disp.DispatcherError("GitHub operation failed (exit 1): Branch not protected (HTTP 404)")
            return self.protection
        if endpoint.startswith(f"repos/{REPO}/commits/{HEAD}/check-runs"):
            if isinstance(self.runs, Exception):
                raise self.runs
            return {"check_runs": [{"name": name} for name in self.runs], "total_count": self.total_runs or len(self.runs)}
        raise AssertionError(f"unexpected doctor call {kind} {args}")


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        subprocess.run(["git", "init", "-q", str(self.checkout)], check=True)
        for key, value in (("user.name", "Pico Service"), ("user.email", "pico@example.test")):
            subprocess.run(["git", "-C", str(self.checkout), "config", key, value], check=True)
        self.state = self.root / "state"
        self.raw = {"queue_repository": QUEUE, "targets": {REPO: str(self.checkout)}, "state_path": str(self.root / "d.sqlite3"),
                    "queue_token_file": str(self.root / "queue-token"), "target_gh_config_dir": str(self.root / "target-gh"),
                    "delivery_expected_checks": {REPO: ["test"]}, "delivery_autopilot": {REPO: {"backend": "claude-code"}}}
        self.config = self.root / "dispatcher.json"
        self.github, self.gh_version, self.git = FakeTarget(), "2.63.0", (0, "sha\trefs/heads/main\n", "")
        self.session = {"backend": "claude-code", "version": "2.1.332", "model": "claude-opus-5-5", "auth_mode": "subscription (claude.ai)"}
        self.running = True
        self.commands = []
        patcher = patch.object(ops.audit_backends, "default_model", return_value="claude-opus-5-5")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_command(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[1:] == ["--version"]:
            return 0, f"gh version {self.gh_version} (2026-01-01)\n", ""
        if argv[0] == "git":
            return self.git
        raise AssertionError(f"unexpected command {argv}")

    def prepare(self, options):
        if isinstance(self.session, Exception):
            raise self.session
        return dict(self.session)

    def doctor(self, **profile):
        self.config.write_text(json.dumps(self.raw))
        resolved = {"profile": profile or None, "dispatcher_config": str(self.config), "state_dir": str(self.state),
                    "source": {"dispatcher_config": "flag", "state_dir": "flag"}}
        report = ops.doctor(REPO, self.checkout, resolved, run=self.run_command, gh=self.github, prepare=self.prepare,
                            running=lambda cfg: self.running)
        return report, {c["id"]: c for c in report["checks"]}

    def test_healthy_target_passes_every_check_without_writing_or_starting_a_model(self):
        report, checks = self.doctor()
        self.assertEqual({k: v["status"] for k, v in checks.items()},
                         {"profile": "warn", "dispatcher_config": "ok", "batch_configuration": "ok", "gh_version": "ok",
                          "queue_credential": "ok", "target_credential": "ok", "repository_policy": "ok", "branch_protection": "ok",
                          "expected_checks": "ok", "auditor": "ok", "git_identity": "ok", "git_transport": "ok",
                          "dispatcher_service": "ok", "execution_admission": "ok"})
        self.assertTrue(report["ready"])
        self.assertIn("no model call was made", checks["auditor"]["detail"])
        self.assertIn("pushing is not tested", checks["git_transport"]["detail"])
        self.assertEqual([c for c in self.commands if c[0] == "git"][0][3:], ["ls-remote", "--heads", "origin"])  # read-only
        self.assertIn("no failing check", ops.render_doctor(report))

    def test_pilot_setup_failures_are_each_one_named_check_with_a_fix(self):
        cases = [
            ("gh_version", lambda: setattr(self, "gh_version", "2.45.0"), "fail", "older than 2.48.0"),          # pilot: gh 2.45
            ("dispatcher_config", lambda: [self.raw.pop("queue_token_file"), self.raw.pop("target_gh_config_dir")],
             "fail", "target_gh_config_dir"),                                                                    # pilot: BATCH_CREDENTIALS
            ("dispatcher_config", lambda: self.raw.pop("delivery_expected_checks"), "fail", "delivery_expected_checks"),
            ("batch_configuration", lambda: self.raw.pop("delivery_autopilot"), "fail", "delivery_autopilot for the target"),
            ("auditor", lambda: setattr(self, "session", ops.audit_backends.Unavailable("AUDIT_AUTH_UNAVAILABLE", "not logged in")),
             "fail", "AUDIT_AUTH_UNAVAILABLE"),                                                                  # pilot: no usable auditor
            ("queue_credential", lambda: setattr(self.github, "label", False), "fail", "404"),
            ("target_credential", lambda: setattr(self.github, "push", False), "fail", "cannot push"),
            ("repository_policy", lambda: setattr(self.github, "policy", None), "fail", "absent"),
            ("repository_policy", lambda: setattr(self.github, "policy", policy(merge={"enabled": False})), "fail", "merge not granted"),
            ("branch_protection", lambda: setattr(self.github, "protection", None), "warn", "no branch protection"),
            ("branch_protection", lambda: [setattr(self.github, "protection", None), setattr(self.github, "rules", [
                {"type": "pull_request", "parameters": {"required_approving_review_count": 1}}])], "fail", "approving review"),  # a ruleset
            ("branch_protection", lambda: self.github.protection.update(required_pull_request_reviews={
                "required_approving_review_count": 0, "require_code_owner_reviews": True}), "fail", "code owner"),
            ("branch_protection", lambda: self.github.protection.update(lock_branch={"enabled": True}), "fail", "locked"),
            ("branch_protection", lambda: self.github.protection.update(required_linear_history={"enabled": True}), "fail", "linear history"),
            ("branch_protection", lambda: setattr(self.github, "rules", disp.DispatcherError("GitHub operation failed (exit 1): HTTP 403")),
             "unknown", "not readable"),
            ("expected_checks", lambda: setattr(self.github, "runs", disp.DispatcherError("GitHub operation failed (exit 1): HTTP 403")),
             "unknown", "not readable"),
            ("expected_checks", lambda: [setattr(self.github, "runs", ["other"]), setattr(self.github, "total_runs", 240)],
             "unknown", "first 100"),
            ("branch_protection", lambda: setattr(self.github, "protection", {"required_status_checks": {"contexts": []}}),
             "warn", "does not require test"),
            ("branch_protection", lambda: setattr(self.github, "protection", {
                "required_status_checks": {"contexts": ["test"]},
                "required_pull_request_reviews": {"required_approving_review_count": 1}}), "fail", "approving review"),
            ("expected_checks", lambda: setattr(self.github, "runs", ["pilot-tests"]), "warn", "did not appear"),
            ("git_transport", lambda: setattr(self, "git", (128, "", "fatal: could not read Username")), "fail", "could not read Username"),
            ("dispatcher_service", lambda: setattr(self, "running", False), "warn", "will not advance"),
        ]
        for identifier, change, status, text in cases:
            with self.subTest(check=identifier, text=text):
                self.setUp()
                change()
                report, checks = self.doctor()
                self.assertEqual(checks[identifier]["status"], status, checks[identifier])
                self.assertIn(text, checks[identifier]["detail"])
                self.assertTrue(checks[identifier]["fix"])
                self.assertEqual(report["ready"], status != "fail")

    def test_git_identity_and_missing_configuration_are_reported(self):
        subprocess.run(["git", "-C", str(self.checkout), "config", "user.email", "not-an-email"], check=True)
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
            for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
                os.environ.pop(name, None)
            _, checks = self.doctor()
        self.assertEqual(checks["git_identity"]["status"], "fail")
        resolved = {"profile": None, "dispatcher_config": None, "state_dir": str(self.state),
                    "source": {"dispatcher_config": "none", "state_dir": "default"}}
        report = ops.doctor(REPO, self.checkout, resolved, run=self.run_command, gh=self.github, prepare=self.prepare)
        self.assertEqual(({c["id"]: c["status"] for c in report["checks"]}["dispatcher_config"], report["ready"]), ("fail", False))

    def test_historical_records_holding_the_launch_slot_are_named(self):
        write(self.state, "git-7d5d1a956bb0", "w--t1", "{not json")
        write(self.state, "oratlas-111111111111", "issue-old1", record("issue-old1", "interrupted"))
        report, checks = self.doctor()
        check = checks["execution_admission"]
        self.assertEqual((check["status"], report["ready"]), ("fail", False))
        for text in ("2 execution record(s)", "w--t1 (unreadable)", "issue-old1 (legacy_interrupted)", str(self.state)):
            self.assertIn(text, check["detail"])
        self.assertIn("pico batch executions", check["fix"])
        self.assertIn("NOT READY", ops.render_doctor(report))

    def test_a_running_execution_is_not_a_failure_but_a_dead_one_holding_the_slot_is(self):
        write(self.state, "tool-222222222222", "issue-live", record("issue-live", "launched", pid=os.getpid(), supervision_version=1))
        report, checks = self.doctor()
        self.assertEqual((checks["execution_admission"]["status"], report["ready"]), ("ok", True))
        self.assertIn("issue-live", checks["execution_admission"]["detail"])
        write(self.state, "tool-222222222222", "issue-dead", record("issue-dead", "launched", pid=2 ** 22 - 3, supervision_version=1))
        self.assertEqual(self.doctor()[1]["execution_admission"]["status"], "fail")

    def test_dispatcher_using_another_runtime_state_directory_is_reported(self):
        self.config.write_text(json.dumps(self.raw))
        db = disp.database(disp.load_config(self.config))
        db.execute("INSERT INTO approvals VALUES (4, 'd', ?, ?, 'issue-x', 'local-mutation', 'approved', NULL)", (REPO, str(self.checkout)))
        db.execute("INSERT INTO admission_blocks VALUES (4, 'EXECUTION_GLOBAL_BARRIER', 'held by w--t1', '[]', '/home/op/.local/state/pi-coding-orchestrator', 'a', 'a')")
        db.execute("INSERT INTO admission_blocks VALUES (9, 'EXECUTION_GLOBAL_BARRIER', 'leftover-row-9', '[]', NULL, 'a', 'a')")  # no approval: ignored
        db.commit()
        db.close()
        report, checks = self.doctor()  # the doctor opens the database itself, read-only
        self.assertEqual(checks["dispatcher_queue"]["status"], "fail")
        self.assertIn("/home/op/.local/state/pi-coding-orchestrator", checks["dispatcher_queue"]["detail"])
        self.assertIn("PI_CODING_ORCHESTRATOR_STATE_DIR", checks["dispatcher_queue"]["fix"])
        self.assertNotIn("leftover-row-9", checks["dispatcher_queue"]["detail"])

    def test_dispatcher_lock_probe_never_blocks_or_takes_over(self):
        cfg = {"state": self.root / "d.sqlite3"}
        self.assertIs(ops.dispatcher_running(cfg), False)  # no lock file: never started
        import fcntl
        with open(self.root / "d.lock", "a+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIs(ops.dispatcher_running(cfg), True)
        self.assertIs(ops.dispatcher_running(cfg), False)


class MaterializationErrorTest(PlannerBase):
    """Pilot: the plan stayed `materializing` with no recorded ticket and no recorded reason."""

    def test_failed_submit_keeps_its_reason_and_says_how_to_recover(self):
        plan = self.prepared()
        self.approve(plan)
        with patch.object(self.queue, "queued", side_effect=disp.DispatcherError("GitHub operation failed (exit 1): HTTP 401")):
            self.refused("QUEUE_UNAVAILABLE", self.run_plan, plan)
        item = planner.status(self.cfg, self.db, REPO, root=self.root)["plans"][0]
        self.assertEqual((item["state"], item["queue_tickets_created"]), ("materializing", 0))
        self.assertIn("QUEUE_UNAVAILABLE", item["reason"])
        self.assertIn("HTTP 401", item["reason"])
        for text in ("0 of 3 queue tickets recorded", "Run `pico batch run` again", "the approval is kept", "none is\n duplicated".replace("\n ", " ")):
            self.assertIn(text, item["next_action"])
        done = self.run_plan(plan)  # same approval, no new confirmation
        self.assertEqual((done["state"], len(self.confirmed), len(self.queue.created)), ("submitted", 1, 3))
        after = planner.status(self.cfg, self.db, REPO, root=self.root)["plans"][0]
        self.assertEqual((after["reason"], after["queue_tickets_created"]), (None, 3))

    def test_unexpected_failure_mid_materialization_is_recorded_too(self):
        plan = self.prepared()
        self.approve(plan)
        self.queue.crash_after_create = 1
        with self.assertRaises(RuntimeError):
            self.run_plan(plan)
        item = planner.status(self.cfg, self.db, REPO, root=self.root)["plans"][0]
        self.assertEqual(item["state"], "materializing")
        self.assertIn("UNEXPECTED_RuntimeError", item["reason"])
        self.assertIn("0 of 3", item["next_action"])  # GitHub created one; it is adopted on the retry
        self.assertEqual(self.run_plan(plan)["queue_issues"], {"A": 201, "C": 202, "B": 203})

    def test_status_names_the_files_it_was_read_from(self):
        resolved = {"profile": None, "dispatcher_config": "/etc/pilot.json", "state_dir": str(self.root),
                    "source": {"dispatcher_config": "environment", "state_dir": "flag"}}
        data = planner.status(self.cfg, self.db, REPO, root=self.root, resolved=resolved)
        self.assertEqual(data["resolved"], {"dispatcher_config": "/etc/pilot.json", "dispatcher_state": str(self.cfg["state"]),
                                            "state_dir": str(self.root), "source": resolved["source"], "profile": False})
        self.assertIsNone(planner.next_action("submitted", None, 3, 3, "finished"))
        self.assertIn("Every queue ticket exists and nothing is authorized yet", planner.next_action("materializing", None, 3, 3, None))
        self.assertIn("Prepare and approve a new plan", planner.next_action("stale", "x", 0, 3, None))


class MergeConsentTest(PlannerBase):
    def plan_for(self, request, **kwargs):
        snap = self.snap(request, **kwargs)
        return planner.prepare(self.proposal(snap, issues=[issue_entry(42)], tasks=[self.tasks()[0]]), snap,
                               checkout=self.checkout, cfg=self.cfg)

    def test_silence_is_not_consent_to_automatic_merging(self):
        silent = self.plan_for("#42 max 2 hours, low risk")
        self.assertIs(silent["source"]["merge_authorized"], False)
        ready = planner.readiness(self.cfg, self.db, silent, gh_json=self.world.gh_json)
        self.assertEqual([b["code"] for b in ready["blockers"]], ["MERGE_NOT_AUTHORIZED"])
        self.assertIsNone(ready["approval_digest"])
        self.assertIn("NOT authorized by the operator", planner.render(silent, ready))
        self.refused("MERGE_NOT_AUTHORIZED", self.approve, silent)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM batch_plans").fetchone()[0], 0)

    def test_affirmative_words_or_the_operator_flag_authorize_it(self):
        for plan in (self.plan_for("#42 automatic PR and merge"), self.plan_for("#42 low risk", allow_merge=True)):
            self.setUp_plan = plan
            self.assertIs(plan["source"]["merge_authorized"], True)
            ready = planner.readiness(self.cfg, self.db, plan, gh_json=self.world.gh_json)
            self.assertEqual(ready["blockers"], [])
            self.assertRegex(planner.render(plan, ready), "Automatic merge: (requested in the operator's request text|authorized with --allow-merge)")
        self.approve(self.plan_for("#42 merge when all gates pass"))

    def test_refusals_and_mere_mentions_are_never_read_as_consent(self):
        refusals = ["do not auto-merge", "don't auto-merge", "no auto-merge", "never auto-merge", "without auto-merging",
                    "don\u2019t merge", "do not under any circumstances merge", "don't you dare to ever merge",
                    "open PRs, I will merge", "I'll merge after review", "leave merging to the maintainers",
                    "hold off on merging", "skip the merge step", "stop before merge", "auto-merge: no", "merge = false",
                    "draft PRs, merge disabled", "PRs only", "low risk but do not merge", "automatic PR, no merge"]
        for text in refusals:
            with self.subTest(refusal=text):
                self.assertIs(planner.merge_intent("#42 " + text), False)
        for text in ("merge conflicts must be avoided", "low risk of merge conflicts", "fix the merge helper in #2", "unmerged work",
                     "max 2 hours", "", "use the merge queue"):
            with self.subTest(silent=text):
                self.assertIsNone(planner.merge_intent("#42 " + text))
        for text in ("automatic PR and merge", "auto-merge only when all gates pass", "merge when all gates pass", "automatically merge",
                     "open PRs then merge them", "automerge", "Never deploy; automatically merge eligible changes",
                     "merge automatically but do not deploy"):
            with self.subTest(consent=text):
                self.assertIs(planner.merge_intent("#42 " + text), True)
        plan = self.plan_for("#42 low risk, do not auto-merge")
        self.refused("MERGE_DECLINED", self.approve, plan)
        self.assertIn("NOT authorized by the operator", planner.render(plan))

    def test_a_prohibition_wins_over_the_flag_and_old_plans_gain_nothing(self):
        declined = self.plan_for("#42 PRs only, do not merge", allow_merge=True)
        self.assertIs(declined["source"]["merge_authorized"], False)
        self.refused("MERGE_DECLINED", self.approve, declined)
        legacy = self.plan_for("#42 low risk")
        del legacy["source"]["merge_authorized"]  # a plan prepared before consent was recorded
        legacy["digest"] = planner.digest(legacy)
        self.refused("MERGE_NOT_AUTHORIZED", self.approve, legacy)
        self.assertFalse(planner.merge_consent(legacy))


class IsolationTest(unittest.TestCase):
    """Pilot: unreadable `w--t1` records in the shared registry came from this test suite."""

    def test_the_suite_never_resolves_the_operators_real_state_or_configuration(self):
        home = Path.home().resolve()
        for path in (hr.state_root(), planner.state_root(), ops.profiles_path()):
            with self.subTest(path=path):
                self.assertNotIn(home, [Path(path).resolve(), *Path(path).resolve().parents])
        self.assertIsNone(planner.default_config())
        self.assertNotIn("PICO_DISPATCHER_CONFIG", os.environ)

    def test_record_writing_tests_declare_their_own_state_directory(self):
        source = (Path(__file__).parent / "test_usage_accounting.py").read_text()
        self.assertIn("PI_ORCHESTRATOR_STATE_DIR", source.split("class InflightTest")[1].split("class ")[0])


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.checkout = self.root / "c"
        self.checkout.mkdir()
        subprocess.run(["git", "init", "-q", str(self.checkout)], check=True)
        subprocess.run(["git", "-C", str(self.checkout), "remote", "add", "origin", f"git@github.com:{REPO}.git"], check=True)
        self.config = self.root / "dispatcher.json"
        self.config.write_text(json.dumps({"queue_repository": QUEUE, "targets": {REPO: str(self.checkout)},
                                           "state_path": str(self.root / "pilot.sqlite3")}))
        self.state = self.root / "state"
        patcher = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "xdg")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PI_ORCHESTRATOR_STATE_DIR", None)  # a bare operator shell: restored by the patch above

    def main(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = planner.main(["--target", str(cwd or self.checkout), *argv])
        return code, out.getvalue(), err.getvalue()

    def trust(self):
        entry = ops.proposed_profile(REPO, self.checkout, self.config, self.state)
        ops.save_profile(entry, lambda e, digest: digest)

    def test_profile_set_needs_a_terminal_and_show_reports_it(self):
        code, _, err = self.main("profile", "set", "--config", str(self.config), "--runtime-state", str(self.state))
        self.assertEqual(code, 1)
        self.assertIn("PROFILE_CANCELLED", err)
        self.assertIn("No trusted profile", self.main("profile", "show")[1])
        self.trust()
        shown = self.main("profile", "show")[1]
        self.assertIn(str(self.config), shown)
        self.assertIn(str(self.state), shown)
        for argv in (("profile", "remove"), ("profile", "--config", "/x", "remove")):
            code, _, err = self.main(*argv)  # dropping the binding needs the operator at a terminal, like creating it
            self.assertEqual(code, 1)
            self.assertIn("PROFILE_CANCELLED", err)
        self.assertIsNotNone(ops.profile_for(REPO))
        raw = json.loads(self.config.read_text())
        raw["state_path"] = str(self.root / "elsewhere.sqlite3")
        self.config.write_text(json.dumps(raw))
        code, _, err = self.main("status")  # the bound file now points at another database
        self.assertEqual(code, 1)
        self.assertIn("PROFILE_MISMATCH", err)

    def test_status_from_a_bare_shell_or_another_directory_reads_the_profiled_database(self):
        self.trust()
        code, out, _ = self.main("--json", "status")
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((data["resolved"]["dispatcher_state"], data["resolved"]["profile"], data["resolved"]["source"]["state_dir"]),
                         (str(self.root / "pilot.sqlite3"), True, "profile"))
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        code, out, err = self.main("--repo", REPO, "status", cwd=elsewhere)  # pilot: TARGET_REPOSITORY_UNRESOLVED
        self.assertEqual(code, 0, err)
        self.assertIn(str(self.root / "pilot.sqlite3"), out)
        code, out, err = self.main("status", "--repo", REPO, cwd=elsewhere)  # the order the `pico` launcher passes it in
        self.assertEqual(code, 0, err)
        subprocess.run(["git", "-C", str(self.checkout), "remote", "set-url", "origin", "git@github.com:someone/else.git"], check=True)
        code, _, err = self.main("--repo", REPO, "status", cwd=elsewhere)  # the profile's checkout was re-pointed
        self.assertEqual(code, 1)
        self.assertIn("PROFILE_MISMATCH", err)
        subprocess.run(["git", "-C", str(self.checkout), "remote", "set-url", "origin", f"git@github.com:{REPO}.git"], check=True)
        code, _, err = self.main("status", cwd=elsewhere)
        self.assertEqual(code, 1)
        self.assertIn("name a repository that has a profile with --repo", err)
        with patch.dict(os.environ, {"PICO_DISPATCHER_CONFIG": str(self.root / "other.json")}):
            code, _, err = self.main("status")
        self.assertEqual(code, 1)
        self.assertIn("PROFILE_MISMATCH", err)

    def test_executions_lists_and_reconcile_needs_a_terminal(self):
        blocked = write(self.state, "git-7d5d1a956bb0", "w--t1", "{not json")
        code, out, _ = self.main("--state-dir", str(self.state), "executions")
        self.assertEqual(code, 0)
        self.assertIn("BLOCKING git-7d5d1a956bb0/w--t1.json", out)
        self.assertIn("process UNKNOWN", out)
        code, _, err = self.main("--state-dir", str(self.state), "executions", "reconcile", "git-7d5d1a956bb0/w--t1.json")
        self.assertEqual(code, 1)
        self.assertIn("EXECUTION_RECONCILE_CANCELLED", err)
        self.assertTrue(blocked.exists())
        code, _, err = self.main("--state-dir", str(self.state), "executions", "reconcile")
        self.assertIn("EXECUTION_NOT_FOUND", err)

    def test_doctor_reports_not_ready_with_exit_one(self):
        code, out, _ = self.main("--dispatcher-config", str(self.config), "--state-dir", str(self.state), "--json", "doctor")
        report = json.loads(out)
        self.assertEqual((code, report["kind"], report["ready"]), (1, "pico-batch-doctor", False))
        self.assertEqual({c["id"]: c["status"] for c in report["checks"]}["batch_configuration"], "fail")


if __name__ == "__main__":
    unittest.main()
