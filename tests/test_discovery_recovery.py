"""Offline recovery controls. A process restart must not replenish the attempt budget."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv


def test_discovery_transient_and_cached_response_preserve_history(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    requests, delays = [], []

    def dispatch(*args):
        requests.append(args)
        if len(requests) == 1:
            raise TimeoutError("private diagnostic")
        return "ok", {}

    for cached in (False, True):
        history = []
        with inv.checkpoint("retry", "frozen") as state:
            answer, metrics = inv.recover(dispatch, "codex", "method", "packet", str, step="test",
                                          journal=state, quota_wait=0, sleep=delays.append, attempt_log=history)
        assert answer == "ok" and metrics["reused"] is cached
        assert history == [dict(number=1, status="waiting", failure="TimeoutError"), dict(number=2, status="done")]
    assert delays == [2] and len(requests) == 2 and requests[0] == requests[1]


def test_discovery_interruptions_spend_slots_even_across_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    calls = []

    def interrupted(*args):
        calls.append(args)
        if len(calls) == 1:
            raise KeyboardInterrupt
        raise inv.cli.Failed("AUDIT_TIMEOUT", "no response")

    for i, expected in enumerate((KeyboardInterrupt, inv.cli.Failed, inv.cli.Failed)):
        history, delays = [], []
        with inv.checkpoint("limited", "frozen") as journal, pytest.raises(expected) as caught:
            inv.recover(interrupted, "claude", "method", "packet", str, step="test", journal=journal,
                        quota_wait=0, sleep=delays.append, attempt_log=history)
        if i == 2:
            assert caught.value.code == "DISCOVERY_ATTEMPTS_EXHAUSTED"
            assert not delays
    assert len(calls) == 3
    assert [a["status"] for a in history] == ["started", "waiting", "blocked"]


def test_discovery_commits_partial_results_then_resumes_without_reopening_peers(tmp_path, monkeypatch):
    from investigation_recovery import digest

    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    sources = {"S1": "Observation one."}
    calls = []

    def dispatch(role, system, prompt):
        calls.append(role)
        if role == "gemini" and calls.count(role) == 1:
            raise inv.cli.Failed("AUDIT_AUTH_FAILED", "sensitive diagnostic")
        return dict(answer="B" if role == "claude" else "A", source="S1", quote=sources["S1"],
                    objection="Check overlap", test="Count rows", status="supported",
                    request="none", occurrences="1"), {}

    identity = inv.identity("Question", sources, discovery=True)
    with inv.checkpoint("partial", identity) as journal:
        failed = inv.investigate("Question", sources, dispatch, discovery=True, journal=journal)
    assert failed["status"] == "blocked" and len(calls) == 3
    assert failed["discovery"]["logical_calls"] == 3
    partial = failed["discovery"]["first_pass"]
    assert set(partial) == {"codex", "claude"}
    with pytest.raises(ValueError, match="does not match"), inv.checkpoint("partial", inv.identity("Question", sources)):
        pass
    with inv.checkpoint("partial", identity) as journal:
        result = inv.investigate("Question", sources, dispatch, discovery=True, journal=journal)
    assert result["status"] == "proposed"
    assert result["differing_answers"] == {"claude":"B"}
    assert calls[3:] == ["gemini", "codex"]
    audit = result["discovery"]
    assert audit["logical_calls"] == audit["limits"]["max_logical_calls"] == 4
    assert audit["packet"] == result["packet"]
    assert audit["first_pass"] == {r:digest(result["reports"][r]) for r in inv.ROLES}
    assert partial.items() <= audit["first_pass"].items()
    assert audit["first_pass_sha256"] == digest({k:audit[k] for k in ("version","packet","methods","first_pass")})
    assert [a["status"] for a in audit["attempts"]["gemini"]] == ["blocked","done"]
    assert "sensitive diagnostic" not in str(audit)
    assert result["calls"]["claude"]["reused"]
    saved = inv.memory(tmp_path, "Question", {}, {}, save=result)
    assert saved["status"] == "saved"
    assert inv.memory(tmp_path, "Question", {}, {})["records"][0]["discovery"] == audit


def test_changed_cached_answer_is_not_a_new_blind_response(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    with inv.checkpoint("sealed", "packet") as state:
        def dispatch(*args):
            return "original", {}
        inv.recover(dispatch, "codex", "method", "packet", str, step="test",
                    journal=state, quota_wait=0, attempt_log=[])
        state.state["steps"]["test"]["answer"] = "rewritten"
        state.write()
    with inv.checkpoint("sealed", "packet") as state, pytest.raises(ValueError, match="response history"):
        inv.recover(lambda *_: pytest.fail("unexpected call"), "codex", "method", "packet", str,
                    step="test", journal=state, quota_wait=0, attempt_log=[])


def test_expanded_packet_must_fit_before_first_call():
    with pytest.raises(ValueError, match="32 KiB"):
        inv.investigate("Q", {"S1":"Observations."}, lambda *_: pytest.fail("unexpected call"),
                        discovery=True, reserve={"S2": ("counts", '"' * 18000)})


def test_quota_wait_survives_interrupt_without_granting_a_second_wait(tmp_path, monkeypatch):
    import investigation_recovery as recovery

    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    monkeypatch.setattr(recovery.time, "time", lambda: 100)
    calls, delays = [], []

    def exhausted(*args):
        calls.append(args)
        raise inv.cli.Failed("AUDIT_QUOTA_EXHAUSTED", "stop")

    def interrupt(delay):
        raise KeyboardInterrupt

    with inv.checkpoint("quota", "frozen") as state, pytest.raises(KeyboardInterrupt):
        inv.recover(exhausted, "codex", "method", "packet", str, step="test", journal=state,
                    quota_wait=30, sleep=interrupt, attempt_log=[])
    monkeypatch.setattr(recovery.time, "time", lambda: 110)
    with inv.checkpoint("quota", "frozen") as state, pytest.raises(inv.cli.Failed):
        inv.recover(exhausted, "codex", "method", "packet", str, step="test", journal=state,
                    quota_wait=30, sleep=delays.append, attempt_log=[])
    assert delays == [20] and len(calls) == 2
