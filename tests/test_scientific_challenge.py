"""Offline scientific challenge contracts. Scripted answers test gates, not model skill."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv

QUESTION = "Which group had the higher withdrawal rate?"
SOURCES = {"S1": "A: 12 withdrawals among 120.", "S2": "B: 8 withdrawals among 40."}
ARITHMETIC = dict(source="S2", quote=SOURCES["S2"], category="arithmetic", materiality="material",
                  objection="winner=A",
                  falsifier="Compare 12/120 against 8/40.",
                  counterfactual="With 120 per arm, A would have the higher rate.",
                  negative_control="Scaling both counts and denominators equally must preserve the order.")


def report(answer, **changes):
    return dict(dict(answer=answer, source="S1", quote=SOURCES["S1"], occurrences="1",
                     objection="Check denominators.", test="Compare proportions.",
                     status="supported", request="none"), **changes)


def run(challenge, *, question=QUESTION, changes=None, red_team=True):
    """Two incorrect count-based answers. Synthesis follows the correct minority by default."""
    seen = []

    def provider(role, system, prompt):
        if "Scientific challenge" in system:
            seen.append(("challenge", role))
            return challenge, {}
        stage = "synthesis" if "Adjudicate" in system else role
        seen.append((stage, role))
        answer = "B" if stage in ("gemini", "synthesis") else "A"
        return dict(report(answer), **(changes or {}).get(stage, {})), {}

    result = inv.investigate(question, SOURCES, provider, discovery=True, red_team=red_team)
    assert len(seen) == result["discovery"]["logical_calls"]
    return result, seen


@pytest.mark.parametrize("objection", ["winner=A", "winner=tie"])
def test_correct_minority_survives_false_alarm_and_challenge_never_counts_as_support(objection):
    baseline, first = run(None, red_team=False)
    expected = dict(ARITHMETIC, objection=objection)
    returned = dict(expected)
    result, seen = run(returned)
    returned["objection"] = "post-hoc edit"
    assert len(first) == 4 and len(seen) == 5
    assert seen[-2:] == [("synthesis", "codex"), ("challenge", "claude")]
    assert result["discovery"]["first_pass_sha256"] == baseline["discovery"]["first_pass_sha256"]
    assert result["reports"] == baseline["reports"]
    assert (result["status"], result["answer"]) == ("proposed", "B")
    graph = result["graph"]
    assert graph["dissent"] == ["claude", "codex"]
    target = graph["target"]
    assert graph["nodes"][target]["cited_sources"] == ["S1"]
    assert graph["nodes"][target]["classification"] == "calculation_verified"
    assert any(n["kind"] == "claim" and n["text"] == "A" and n["classification"] == "calculation_contradicted"
               for n in graph["nodes"].values())
    assert result["challenge"]["target"] == target
    assert result["challenge"]["resolution"] == "refuted_by_calculation"
    assert expected.items() <= result["challenge"].items()
    nodes = graph["nodes"]
    assert nodes["challenge"]["kind"] == "challenge"
    assert nodes["resolution"]["kind"] == "resolution"
    links = {(e["start"], e["end"]) for e in graph["edges"]}
    assert {("challenge", target), ("challenge", "span-challenge"), ("span-challenge", "S2"),
            ("resolution", "challenge")} <= links
    assert all(a in nodes and b in nodes for a, b in links)


@pytest.mark.parametrize("objection", [
    "A has more withdrawals. Its rate might be higher.",
    "winner=B",  # No conflict with the verified answer.
    "winner=C",  # No such label in the trace.
    "winner = A",
    "winner=A. The arms may also contain overlapping participants.",
    "winner=A\nBaseline severity may differ.",
])
def test_arithmetic_label_alone_cannot_discharge_a_material_objection(objection):
    result, _ = run(dict(ARITHMETIC, objection=objection))
    assert result["claim_check"]["status"] == "verified"
    assert result["challenge"]["objection"] == objection
    assert result["challenge"]["resolution"] == "unresolved"
    assert (result["status"], result["answer"]) == ("open", None)
    assert result["graph"]["classification"] == "unresolved"


@pytest.mark.parametrize(("category", "objection"), [
    ("shared_data", "Participants may be counted in both arms."),
    ("confounding", "Baseline severity may explain the imbalance."),
    ("selective_reporting", "Only one of several follow-up windows is shown."),
    ("invalid_inference", "The denominators may refer to different populations."),
    ("other", "Withdrawals may be coded differently at the two sites."),
    ("other", "winner=A"),
])
def test_verified_calculation_cannot_clear_material_design_concerns(category, objection):
    result, _ = run(dict(ARITHMETIC, category=category, objection=objection))
    assert result["claim_check"]["status"] == "verified"
    assert result["challenge"]["resolution"] == "unresolved"
    assert (result["status"], result["answer"]) == ("open", None)
    assert result["graph"]["classification"] == "unresolved"
    assert result["graph"]["prior_classification"] == "calculation_verified"


@pytest.mark.parametrize(("materiality", "status", "answer", "resolution"), [
    ("material", "open", None, "unresolved"),
    ("advisory", "proposed", "B", "advisory"),
])
def test_unchecked_proposal_has_no_automatic_arithmetic_defense(materiality, status, answer, resolution):
    result, _ = run(dict(ARITHMETIC, materiality=materiality), question="Which arm looks worse?")
    assert result["claim_check"]["status"] == "unchecked"
    assert result["challenge"]["resolution"] == resolution
    assert (result["status"], result["answer"]) == (status, answer)


@pytest.mark.parametrize(("stage", "change", "expected"), [
    ("gemini", {"quote": "fabricated quotation"}, "blocked"),
    ("claude", {"occurrences": "2"}, "contradicted"),
    ("codex", {"status": "insufficient"}, "open"),
    ("synthesis", {"status": "insufficient"}, "open"),
    ("synthesis", {"answer": "A"}, "contradicted"),
    ("synthesis", {"answer": "possibly B"}, "open"),
])
def test_challenge_never_reopens_a_withheld_decision(stage, change, expected):
    result, seen = run(dict(ARITHMETIC, materiality="advisory"), changes={stage: change})
    assert all(step != "challenge" for step, _ in seen)
    assert (result["status"], result["answer"]) == (expected, None)


@pytest.mark.parametrize("change", [
    {"answer": "override"}, {"category": "unsupported"}, {"materiality": "resolved"},
    {"source": "S3"}, {"source": "S1"}, {"quote": "B: 8"}, {"quote": "altered quotation"},
    {"falsifier": 3}, {"negative_control": "   "}, {"counterfactual": ["invalid"]},
    {"objection": "x" * 1601},
])
def test_invalid_challenge_blocks_even_an_advisory_verified_answer(change):
    payload = dict(ARITHMETIC, materiality="advisory")
    payload.update(change)
    result, seen = run(payload)
    assert seen[-1] == ("challenge", "claude") and len(seen) == 5
    assert (result["status"], result["answer"]) == ("blocked", None)
    assert result["graph"]["classification"] == "blocked"
    assert result["failures"] and result["reports"]["synthesis"]["answer"] == "B"


@pytest.mark.parametrize("field", ARITHMETIC)
def test_every_challenge_field_is_required(field):
    payload = dict(ARITHMETIC, materiality="advisory")
    del payload[field]
    result, _ = run(payload)
    assert (result["status"], result["answer"]) == ("blocked", None)


@pytest.mark.parametrize("citation", ["S2", "S3"])
def test_one_challenge_after_expansion_sees_and_can_cite_only_released_sources(citation):
    reserve = {"S2": ("second arm", SOURCES["S2"]), "S3": ("other arm", "withheld-839")}
    observed = []
    proposal = "Arm B appears worse."

    def provider(role, system, prompt):
        assert all(marker not in system + prompt for marker in ("withheld-839", "cohort-735", "metric-621"))
        if "Scientific challenge" in system:
            assert role == "claude" and all(actor not in prompt for actor in inv.ROLES)
            observed.append(json.loads(prompt))
            return dict(ARITHMETIC, materiality="advisory", source=citation, quote=reserve[citation][1]), {}
        assert proposal not in prompt
        if "Adjudicate" in system:
            return report(proposal), {"marker": "metric-621"}
        if json.loads(prompt)["available"]:
            return report("unknown", request="S2", status="insufficient"), {}
        return report("B"), {"marker": "metric-621"}

    result = inv.investigate("Which arm looks worse?", {"S1": SOURCES["S1"]}, provider,
                             discovery=True, red_team=True, reserve=reserve,
                             origins={"S1": ["cohort-735"], "S2": ["cohort-735"]})
    expected = ("proposed", proposal) if citation == "S2" else ("blocked", None)
    assert (result["status"], result["answer"]) == expected
    assert result["discovery"]["logical_calls"] == 8
    assert len(observed) == 1 and observed[0]["target"] == proposal
    assert observed[0]["sources"] == SOURCES
    assert result["initial"]["requested"] == ["S2"]
    assert "challenge" not in result["initial"]["graph"]["nodes"]
    assert "S3" not in result["graph"]["nodes"]
