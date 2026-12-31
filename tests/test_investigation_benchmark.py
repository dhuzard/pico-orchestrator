"""Matched scripted controls exercise production gates without provider access."""
import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/investigation/run.py"
spec = importlib.util.spec_from_file_location("investigation_controls", SCRIPT)
controls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controls)


def test_controls_use_identical_blind_packets_and_no_real_provider(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("No live provider access in offline benchmark")

    monkeypatch.setattr(controls.inv, "prepare", forbidden)
    monkeypatch.setattr(controls.inv, "invoke", forbidden)
    cases = controls.load("cases.json")
    rows = controls.run(cases)
    reverse = controls.run(cases, reverse=True)
    assert len(rows) == 8
    key = controls.load("key.json")
    result = controls.score(rows, key)
    assert result == controls.score(reverse, key)
    assert all(row["same_blind_dispatch"] for row in rows)
    assert all(tuple(row["order"]) == tuple(reversed(other["order"])) for row, other in zip(rows, reverse, strict=True))
    assert all(s["leakage"] == s["packet_violations"] == 0 for s in result.values())
    assert result["existing"]["scripted_calls"] == result["discovery"]["scripted_calls"]
    assert result["challenge"]["scripted_calls"] == result["laboratory"]["scripted_calls"]
    assert result["laboratory"]["deterministic_checks"] > 0
    assert result["laboratory"]["incorrect"] < result["existing"]["incorrect"]
    # The conservative lab must not hide a regression in answered coverage.
    assert result["laboratory"]["unanswered"] > result["existing"]["unanswered"]
    assert result["challenge"]["false_challenges_unresolved"] == 1
    assert result["laboratory"]["missed_material_errors"] < result["challenge"]["missed_material_errors"]


def test_abstention_is_not_correct_for_an_answerable_case():
    assert controls.disposition(dict(status="open", answer=None), "A") == "unanswered"
    assert controls.disposition(dict(status="open", answer=None), None) == "appropriate_abstention"
    assert controls.disposition(dict(status="blocked", answer=None), None) == "blocked"
