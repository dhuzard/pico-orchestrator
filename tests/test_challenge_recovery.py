"""Offline checks for the opt-in boundary, schema dispatch, history and attempt budget."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv
from investigation_recovery import digest

QUESTION = "Does the evidence identify an effect?"
SOURCES = {"S1": "Observation in one sample only."}
ANSWER = dict(source="S1", quote=SOURCES["S1"], answer="No estimate available", status="supported",
              request="none", occurrences="1", objection="Selection bias", test="Compare sample sizes")
CHALLENGE = dict(source="S1", quote=SOURCES["S1"], category="selective_reporting", materiality="material",
                 objection="The record might omit an existing comparison.",
                 falsifier="Look for a second group with a reported effect in the same record.",
                 counterfactual="With a second group, a between-group effect might be estimable.",
                 negative_control="Check that a single-group record yields no between-group estimate.")


def test_preview_and_mode_binding(monkeypatch, capsys):
    monkeypatch.setattr(inv, "prepare", lambda: pytest.fail("unexpected provider access"))
    args = [inv.__file__, str(Path(inv.__file__).parents[1]), "--source", "docs/three-model-review.md",
            "--question", QUESTION, "--red-team", "--preview"]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        inv.main()
    monkeypatch.setattr(sys, "argv", [*args, "--discovery"])
    assert inv.main() == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["discovery"]["logical_calls"] == 0
    assert preview["discovery"]["limits"]["max_logical_calls"] == 5
    with pytest.raises(ValueError):
        inv.investigate(QUESTION, SOURCES, lambda *_: pytest.fail("unexpected call"), red_team=True)


def test_claude_schema_and_model_check(monkeypatch):
    schemas = []
    served = ["pinned"]

    def audit(session, system, prompt, schema, *, timeout):
        schemas.append(schema)
        return {}, {}, {"served_models": served}

    monkeypatch.setattr(inv.cli, "run_audit", audit)
    sessions = {"claude": {"model":"pinned"}}
    inv.invoke("claude", inv.SYSTEM, "blind", sessions)
    inv.invoke("claude", inv.challenge.SYSTEM, "challenge", sessions)
    assert schemas == [inv.SCHEMA, inv.challenge.SCHEMA]
    assert set(schemas[1]["required"]) == set(CHALLENGE)
    served[:] = ["unapproved"]
    with pytest.raises(ValueError, match="Unexpected Claude"):
        inv.invoke("claude", inv.challenge.SYSTEM, "challenge", sessions)


def test_blocked_challenge_resumes_only_failed_step_and_preserves_audit(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    binding = inv.identity(QUESTION, SOURCES, discovery=True, red_team=True)
    calls = []

    def dispatch(role, system, prompt):
        calls.append((role, system, prompt))
        if system == inv.challenge.SYSTEM:
            assert role == "claude"
            if len(calls) == 5:
                raise inv.cli.Failed("AUDIT_AUTH_FAILED", "sensitive diagnostic")
            return CHALLENGE, {}
        return ANSWER, {}

    def run():
        with inv.checkpoint("trial", binding) as journal:
            return inv.investigate(QUESTION, SOURCES, dispatch, discovery=True, red_team=True, journal=journal)

    blocked = run()
    assert len(calls) == 5 and blocked["status"] == "blocked" and blocked["answer"] is None
    assert blocked["failures"] == blocked["discovery"]["failures"] == {"challenge":"AUDIT_AUTH_FAILED"}
    assert "sensitive diagnostic" not in str(blocked)
    with pytest.raises(ValueError), inv.checkpoint("trial", inv.identity(QUESTION, SOURCES, discovery=True)):
        pass
    resumed = run()
    cached = run()
    assert len(calls) == 6 and calls[-1] == calls[-2]
    assert resumed["status"] == "open" and resumed["answer"] is None
    assert resumed["discovery"]["first_pass_sha256"] == blocked["discovery"]["first_pass_sha256"]
    assert resumed["discovery"]["challenge_report"] == digest(CHALLENGE)
    assert [a["status"] for a in resumed["discovery"]["attempts"]["challenge"]] == ["blocked","done"]
    assert cached["calls"]["challenge"]["reused"]
    assert cached["graph"] == resumed["graph"]
    assert inv.memory(tmp_path, QUESTION, {}, {}, save=cached)["status"] == "saved"
    recalled = inv.memory(tmp_path, QUESTION, {}, {})
    assert recalled["review_needed"] and recalled["records"][0]["graph"] == cached["graph"]
    assert SOURCES["S1"] not in json.dumps(recalled)


def test_challenge_exhaustion_cannot_reopen_discovery(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    submitted = []

    def reject(role, system, prompt):
        submitted.append(role)
        return ({} if system == inv.challenge.SYSTEM else ANSWER), {}

    for _ in range(4):
        with inv.checkpoint("bounded", "test") as journal:
            result = inv.investigate(QUESTION, SOURCES, reject, discovery=True, red_team=True, journal=journal)
        assert result["status"] == "blocked" and result["answer"] is None
    assert result["failures"] == {"challenge":"DISCOVERY_ATTEMPTS_EXHAUSTED"}
    assert len(submitted) == 7


def test_shared_cohort_challenge_does_not_inflate_evidence_or_declare_an_error():
    sources = {"S1": "Participants P1-P20 at baseline.", "S2": "Follow-up of P1-P20."}
    origins = {"S1": ["private-cohort"], "S2": ["private-cohort"]}

    def dispatch(role, system, prompt):
        assert "private-cohort" not in prompt
        if system == inv.challenge.SYSTEM:
            families = json.loads(prompt)["provenance"]
            assert families["S1"]["family"] == families["S2"]["family"]
            return dict(source="S2", quote=sources["S2"], category="shared_data", materiality="material",
                        objection="Follow-up may reuse all 20 participants.",
                        falsifier="Compare enrollment IDs and look for overlap across reports.",
                        counterfactual="Independent enrollment would give disjoint enrollment IDs.",
                        negative_control="Compare against a separate registry with known zero overlap."), {}
        sid = "S2" if role == "gemini" else "S1"
        return dict(ANSWER, source=sid, quote=sources[sid], answer="Two independent cohorts"), {}

    result = inv.investigate("How many independent cohorts?", sources, dispatch,
                             discovery=True, red_team=True, origins=origins)
    graph = result["graph"]
    assert graph["nodes"][graph["target"]]["families"] == 1
    assert result["challenge"]["resolution"] == "unresolved"
    assert result["status"] == "open" and result["answer"] is None
