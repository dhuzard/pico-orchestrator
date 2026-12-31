"""Focused runtime tests for the laboratory, without live providers."""
from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv


def plan(tests, hypotheses="abc"):
    return dict(version=1, baseline=hypotheses[0], hypotheses=[dict(id=h, answer=h, description="Hypothesis " + h)
                for h in hypotheses], tests=tests)


def count(tid, predictions, *, effort="low", sid="S1", quote="x"):
    return dict(id=tid, effort=effort, operation="count", sources=[sid], quote=quote,
                predictions=dict(zip("abc", predictions, strict=True)))


def provider(role, system, prompt):
    return dict(answer="b", source="S1", quote="Observations x.", occurrences="1", objection="Check counts",
                test="Count x", request="none", status="supported"), {}


def test_minimax_effort_id_parity_with_reassessment():
    # Existing Reassessment fixture favors three-way discrimination even if
    # cheaper two-way split exists; cost then ID break the remaining ties.
    candidates = [count("cheap", [0, 0, 1]), count("best", [0, 1, 2], effort="high"),
                  count("efficient", [0, 1, 2]), count("zzz", [0, 1, 2])]
    for order in (candidates, list(reversed(candidates))):
        result = inv.investigate("Question", {"S1": "Observations x."}, provider, discovery=True, lab=plan(order))
        assert result["lab"]["executed"][0]["id"] == "efficient"
        assert result["lab"]["survivors"] == ["b"]
        assert result["lab"]["failed"] == ["a", "c"]
        assert result["lab"]["stop"] == "one_consistent"
        assert result["answer"] == "b"


def test_plan_validates_before_dispatch_and_copies_mutable_operator_input():
    source = {"S1": "Observations x."}
    design = plan([count("test", [0, 1, 2])])
    invalid = deepcopy(design)
    invalid["tests"][0]["operation"] = "shell"
    with pytest.raises(ValueError):
        inv.investigate("Question", source, lambda *_: pytest.fail("unexpected call"), discovery=True, lab=invalid)

    def mutate(*args):
        design["tests"][0]["predictions"]["b"] = 30
        return provider(*args)

    result = inv.investigate("Question", source, mutate, discovery=True, lab=design)
    assert result["lab"]["precommit"]["plan"]["tests"][0]["predictions"]["b"] == 1
    assert result["lab"]["survivors"] == ["b"]
    assert result["discovery"]["logical_calls"] == 4


def test_known_shared_family_cannot_supply_repeated_observations():
    design = plan([count("a-test", [1, 1, 2]), count("b-test", [1, 2, 1], sid="S2")])
    result = inv.investigate("Question", {"S1": "Observations x.", "S2": "Alternative text x x."}, provider,
                             discovery=True, lab=design, origins={"S1": ["cohort"], "S2": ["cohort"]})
    evidence = result["lab"]
    assert evidence["stop"] == "repeated_evidence"
    assert evidence["stop_test"] == "b-test"
    assert [row["id"] for row in evidence["executed"]] == ["a-test"]
    assert evidence["failed"] == ["c"]
    assert evidence["survivors"] == ["a", "b"]
    assert result["status"] == "open" and result["answer"] is None


def test_resume_preserves_failed_alternatives_and_validates_replayed_rows(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    design = plan([count("test", [0, 1, 2])])
    sources = {"S1": "Observations x."}
    binding = inv.identity("Question", sources, discovery=True, lab=design)
    with inv.checkpoint("lab", binding) as journal:
        result = inv.investigate("Question", sources, provider, discovery=True, lab=design, journal=journal)
    with inv.checkpoint("lab", binding) as journal:
        resumed = inv.investigate("Question", sources, lambda *_: pytest.fail("cached provider called"),
                                  discovery=True, lab=design, journal=journal)
        assert resumed["lab"] == result["lab"]
        journal.state["steps"]["run/lab/progress"]["executed"][0]["outcome"] = True  # bool != integer
        journal.write()
    with inv.checkpoint("lab", binding) as journal, pytest.raises(ValueError, match="observation changed"):
        inv.investigate("Question", sources, lambda *_: pytest.fail("cached provider called"),
                        discovery=True, lab=design, journal=journal)


def test_untested_hypotheses_never_get_consistency_label():
    result = inv.investigate("Question", {"S1": "Observations x."}, provider, discovery=True,
                             lab=plan([count("test", [0, 1, 2])]), lab_budget=0)
    assert result["lab"]["stop"] == "budget"
    assert result["answer"] is None
    assert {node["status"] for node in result["graph"]["nodes"].values() if node["kind"] == "hypothesis"} == {"untested"}


def test_cannot_add_or_omit_lab_after_work_started_in_same_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    design = plan([count("test", [0, 1, 2])])
    sources = {"S1": "Observations x."}
    # Direct API callers may choose their own arbitrary checkpoint identity.
    with inv.checkpoint("late", "arbitrary") as journal:
        inv.investigate("Question", sources, provider, discovery=True, journal=journal)
        with pytest.raises(ValueError, match="precommit missing"):
            inv.investigate("Question", sources, lambda *_: pytest.fail("unexpected call"),
                            discovery=True, lab=design, journal=journal)
    with inv.checkpoint("omit", "arbitrary") as journal:
        inv.investigate("Question", sources, provider, discovery=True, lab=design, journal=journal)
        with pytest.raises(ValueError, match="omit"):
            inv.investigate("Question", sources, lambda *_: pytest.fail("unexpected call"),
                            discovery=True, journal=journal)
        del journal.state["steps"]["run/lab/plan"]
        del journal.state["steps"]["run/lab/progress"]
        with pytest.raises(ValueError, match="precommit missing"):
            inv.investigate("Question", sources, lambda *_: pytest.fail("unexpected call"),
                            discovery=True, lab=design, journal=journal)
