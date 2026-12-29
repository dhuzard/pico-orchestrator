"""Offline contracts for the read-only investigation and paired decision pilot."""
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import benchmark_metrics
import investigate as inv
import investigation_pilot as pilot
import parent_orchestration as parent
import workspace_run

RECORDS = {"S1": "Observed twenty trials."}
REPORT = dict(request="none", occurrences="1", answer="A", source="S1", quote="twenty trials", objection="Selection bias",
              test="Repeat with a new sample", status="supported")


def test_blind_parallel_then_adjudicate():
    barrier = threading.Barrier(3)
    packets = []

    def call(role, system, prompt):
        if "Adjudicate" not in system:
            packets.append(prompt)
            barrier.wait(timeout=5)
            return dict(REPORT, answer="rival" if role == "claude" else "A"), {}
        assert role == "codex" and "rival" in prompt
        assert "claude" not in prompt
        return REPORT, {}

    result = inv.investigate("Which explanation fits?", RECORDS, call)
    assert len(set(packets)) == 1 and len(packets) == 3 and "rival" not in packets[0]
    assert result["status"] == "proposed" and result["differing_answers"] == {"claude": "rival"}
    assert len(result["calls"]) == 4


@pytest.mark.parametrize("change,status", [
    ({"quote": "made up citation"}, "blocked"), ({"source": "S3"}, "blocked"),
    ({"quote": "t"}, "blocked"), ({"status": "insufficient"}, "open"),
    ({"status": "approved"}, "blocked"), ({"test": ""}, "blocked"),
])
def test_bad_evidence_never_returns_a_decision(change, status):
    def call(role, *_):
        return (dict(REPORT, **change) if role == "gemini" else REPORT), {}

    result = inv.investigate("Test this claim", RECORDS, call)
    assert result["status"] == status and result["answer"] is None
    if status == "blocked":
        assert "synthesis" not in result["reports"]


def test_preflight_failure_and_one_arm_failure_never_score():
    def fail(*args):
        raise inv.cli.Failed("AUDIT_TIMEOUT", "no response")
    result = pilot.compare({}, {"gemini": "missing"}, run=fail)
    assert result["paired"] == 0 and result["correct_on_pairs"]["solo"] is None
    assert all(r["trio"]["status"] == "skipped" for r in result["cases"])
    assert result["cases"][0]["solo"]["status"] == "blocked"
    assert result["cases"][1]["solo"]["status"] == "skipped"


def test_whole_paired_harness_with_constant_response_control():
    calls = []

    def fixed(role, system, prompt, sessions):
        sources = json.loads(prompt.split("\nReports\n")[0])["sources"]
        calls.append(role)
        return dict(REPORT, quote=sources["S1"]), {}
    result = pilot.compare({}, {}, run=fixed)
    assert result["paired"] == 8 and len(calls) == 72
    assert result["correct_on_pairs"] == {"solo": 2, "review": 2, "trio": 2}
    for r in result["cases"]:
        assert r["solo"]["packet"] == r["review"]["packet"] == r["trio"]["packet"]


def test_snapshot_is_committed_bounded_and_no_links(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", tmp_path, *args], check=True)

    git("init", "-q")
    (tmp_path / "source").write_text("committed evidence")
    (tmp_path / "link").symlink_to("source")
    (tmp_path / "oversize").write_text("x" * 24001)
    (tmp_path / "config").write_text("password=synthetic-secret")
    git("add", ".")
    git("-c", "user.name=Pico", "-c", "user.email=pico@example.org", "commit", "-qm", "test")
    (tmp_path / "source").write_text("draft")
    assert inv.snapshot(tmp_path, ["source"])[2] == {"S1": "committed evidence"}
    other = tmp_path / "other"
    other.mkdir()
    git("-C", "other", "init", "-q")
    (other / "source").write_text("secondary evidence")
    git("-C", "other", "add", "source")
    git("-C", "other", "-c", "user.name=Pico", "-c", "user.email=pico@example.org", "commit", "-qm", "other")
    manifest, texts = inv.bundle(tmp_path, ["source"], [(str(other), "source")])
    assert texts == {"S1": "committed evidence", "S2": "secondary evidence"}
    assert manifest["S1"]["revision"] != manifest["S2"]["revision"]
    for f in ["link", "oversize", "config", "../source", ".env", "missing"]:
        with pytest.raises(ValueError):
            inv.snapshot(tmp_path, [f])


@pytest.mark.parametrize("missing_first", [True, False])
def test_partial_worker_measurements_are_lower_bounds(tmp_path, missing_first):
    known = dict(input_tokens=100, output_tokens=10, cached_tokens=0, cache_write_tokens=0, total_tokens=110)
    data = {}
    events = [dict(duration_ms=80), known]
    for e in events if missing_first else reversed(events):
        parent._usage_event(data, dict(backend="pi-subagent", **e))
    data["context"]["lead_usage"] = known
    run = dict(run_id="check", parent_orchestration=data)
    (tmp_path / "check.json").write_text(json.dumps(run))
    report = benchmark_metrics.run_report(run)
    assert report["spend_tokens"] == 220 and not report["spend_complete"]
    assert report["context_efficiency"]["all_input_volume_tokens"] is None
    budget = workspace_run.budget_state({"budget": {"max_tokens": 230}},
                                        {"tasks": {"T": {"run_id": "check"}}}, tmp_path)
    assert budget["incomplete"] and budget["spent_tokens"] == 220


@pytest.mark.parametrize("error", ["tool", "model", "duplicate", "none"])
def test_neon_stream_validation(monkeypatch, error):
    identity = {"backend_executable": "/example/agy"}
    monkeypatch.setattr(inv.pico_trio, "agy_identity", lambda: identity)
    events = [{"event": "init", "init": {"model": "neon", "permission_mode": "request-review"}},
              {"event": "result", "result": {"status": "SUCCESS", "num_turns": 1,
                                             "response": json.dumps(REPORT)}}]
    if error == "tool":
        events.insert(1, {"event": "step_update", "step_update": {"step_type": "tool"}})
    if error == "model":
        events[0]["init"]["model"] = "other"
    if error == "duplicate":
        events.append(events[-1])

    def execute(argv, **kwargs):
        assert "evidence" not in argv and "--sandbox" in argv and "evidence" in kwargs["stdin"]
        assert "GITHUB_TOKEN" not in kwargs["env"]
        return 0, "\n".join(map(json.dumps, events)), ""

    monkeypatch.setattr(inv.cli, "execute", execute)
    session = dict(identity=identity, executable="/example/agy", model="neon")
    if error == "none":
        assert inv.neon(session, "evidence")[0] == REPORT
    else:
        with pytest.raises(ValueError):
            inv.neon(session, "evidence")


def test_resume_runs_only_missing_provider_then_synthesis(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    calls = []

    def interrupted(role, *_):
        calls.append(role)
        if role == "gemini":
            raise inv.cli.Failed("AUDIT_QUOTA_EXHAUSTED", "quota")
        return REPORT, {}

    with inv.checkpoint("demo", "frozen") as state:
        result = inv.investigate("Q", RECORDS, interrupted, journal=state)
        assert result["status"] == "blocked" and len(calls) == 3
        assert state.path.stat().st_mode & 0o077 == 0
        with pytest.raises(ValueError, match="already running"), inv.checkpoint("demo", "frozen"):
            pass
    calls.clear()

    def resume(role, *_):
        calls.append(role)
        return REPORT, {}

    with inv.checkpoint("demo", "frozen") as state:
        result = inv.investigate("Q", RECORDS, resume, journal=state)
        assert result["status"] == "proposed" and calls == ["gemini", "codex"]
        assert result["calls"]["codex"]["reused"]
        assert result["calls"]["gemini"]["attempts"] == 2
        assert inv.investigate("different", RECORDS, resume, journal=state)["status"] == "blocked"
        assert len(calls) == 2
    with pytest.raises(ValueError, match="does not match"), inv.checkpoint("demo", "changed"):
        pass


@pytest.mark.parametrize("reason,delays", [
    ("AUDIT_TIMEOUT", [2, 4]), ("AUDIT_QUOTA_EXHAUSTED", [30]), ("AUDIT_AUTH_FAILED", []),
])
def test_recovery_is_bounded(reason, delays):
    waits = []

    def unavailable(*_):
        raise inv.cli.Failed(reason, "synthetic failure")

    with pytest.raises(inv.cli.Failed):
        inv.recover(unavailable, "codex", "system", "prompt", str,
                    journal=None, step="test", quota_wait=30, sleep=waits.append)
    assert waits == delays


def test_preflight_sends_no_repository_data(monkeypatch):
    def answer(role, system, prompt, sessions):
        assert json.loads(prompt)["sources"] == {"S1": "The reference value is seven."}
        return dict(REPORT, quote="reference value", answer="7"), {}
    monkeypatch.setattr(inv, "invoke", answer)
    assert inv.probe(dict.fromkeys(inv.ROLES), {})["status"] == "complete"
    assert inv.probe({"codex": {}}, {"gemini": "missing"})["status"] == "blocked"


def test_expansion_keeps_objections_blind_and_reserves_private():
    seen = []

    def reply(role, system, prompt):
        packet = json.loads(prompt.split("\nReports\n")[0])
        seen.append((role, prompt))
        assert "unused content" not in prompt
        if packet["available"]:
            assert packet["available"]["S2"] == "controls"
            assert "control data" not in prompt
            if role == "claude":
                return dict(REPORT, status="insufficient", request="S2", objection="control missing"), {}
        else:
            assert packet["sources"]["S2"] == "control data"
            assert ("control missing" in prompt) == ("Adjudicate" in system)
        return REPORT, {}

    result = inv.investigate("Q", RECORDS, reply, reserve={"S2": ("controls", "control data"),
                                                          "S3": ("archive", "unused content")})
    assert result["status"] == "proposed" and len(seen) == 7
    assert result["initial"]["requested"] == ["S2"]
    assert result["initial"]["ledger"]["claude"]["objection"] == "control missing"


@pytest.mark.parametrize("change,status", [
    (dict(occurrences="2"), "contradicted"),
    (dict(request="S99", status="insufficient"), "blocked"),
])
def test_bad_observation_or_unknown_request_stops_synthesis(change, status):
    def reply(role, system, prompt):
        assert "Adjudicate" not in system
        return (dict(REPORT, **change) if role == "gemini" else REPORT), {}

    result = inv.investigate("Q", RECORDS, reply, reserve={"S2": ("controls", "control data")})
    assert result["status"] == status and result["answer"] is None


@pytest.mark.parametrize("review", [False, True])
def test_candidate_visibility(review):
    def reply(role, system, prompt):
        if role != "codex":
            assert ("private candidate" in prompt) == review
        return (dict(REPORT, answer="private candidate") if role == "codex" else REPORT), {}

    assert inv.investigate("Q", RECORDS, reply, review=review)["status"] == "proposed"


@pytest.mark.parametrize(("answer", "expected"), [("Active", "contradicted"), ("Control", "proposed"),
                                                  ("Control, probably", "open")])
def test_rate_check_overrides_exact_quotes(answer, expected):
    source = "Active: 12 withdrawals among 120. Control: 8 withdrawals among 40."
    result = inv.investigate("Which group had the higher withdrawal rate?", {"S1": source},
                             lambda *_: (dict(REPORT, quote=source, answer=answer), {}))
    assert result["status"] == expected
    assert [x["exact"] for x in result["claim_check"]["trace"]] == ["1/10", "1/5"]
    assert result["answer"] == ("Control" if expected == "proposed" else None)


def test_claim_dimensions_and_invalid_input():
    verify = inv.claim_checks.verify
    assert verify("Which arm has the longer duration?", {"S1":"A: 1200 ms. B: 1 s"}, "A")["status"] == "verified"
    assert verify("Which site has the shorter distance?", {"S1":"A: 1.5 m. B: 150 cm"}, "tie")["status"] == "verified"
    for text in ("A: 3 m. B: 1 s", "A: 1 m. A: 2 m", "A: 2 m. B: 3 m. Note an error."):
        assert verify("Which site has the shorter distance?", {"S1":text}, "A")["status"] == "unresolved"
    assert verify("Which group had the higher rate?", {"S1":"A: 1 events of 0. B: 2 events of 3"}, "A")["status"] == "unresolved"


def test_rate_control_with_indefinite_article():
    source = {"S1": "Active: 12 withdrawals among 120. Control: 8 withdrawals among 40."}
    assert inv.claim_checks.verify("Which group had a higher rate?", source, "Active")["status"] == "contradicted"
