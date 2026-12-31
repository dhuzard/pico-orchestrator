"""Offline paired controls run the real assessment and investigation validators."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/adaptive/run.py"
spec = importlib.util.spec_from_file_location("adaptive_pilot", SCRIPT)
pilot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pilot)


def test_control_is_paired_counterbalanced_and_blind(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No real provider allowed")

    monkeypatch.setattr(pilot.inv, "prepare", forbidden)
    monkeypatch.setattr(pilot.inv, "invoke", forbidden)
    prompts = []

    def spy(role, system, prompt):
        assert "key.json" not in prompt and "expected" not in prompt
        prompts.append(prompt)
        return pilot.scripted(role, system, prompt)

    run = pilot.compare(spy)
    assert len(prompts) == 80
    assert sum('"decisions"' in p for p in prompts) == 32
    assert run["summary"]["paired"] == 8
    assert run["summary"]["discordance"] == dict(both=3, neither=5, static_only=0, adaptive_only=0)
    assert run["summary"]["net_correct"] == 0
    assert [r["order"][0] for r in run["rows"]] == ["static","adaptive"] * 4
    for row in run["rows"]:
        assert row["arms"]["static"]["packet"] == row["arms"]["adaptive"]["packet"]
        assert row["shared"]["update"]["first_pass_context"] == "prior_draft"
        assert {r["first_pass_context"] for r in row["arms"].values()} == {"advice"}
        assert len({r["calls"]["codex"]["dispatch_digest"] for r in row["arms"].values()}) == 2
        assert [p["next"] for p in row["plan"]] == ["check_direct", "evaluate_with_route_task"]
    assert run["resources"]["static"]["token_totals"] is None


def test_failure_stops_and_never_appears_as_zero_accuracy():
    def unavailable(*_):
        raise ValueError("no response")

    result = pilot.compare(unavailable)
    assert result["summary"]["paired"] == 0
    assert result["summary"]["net_correct"] is None
    assert result["summary"]["outcomes"]["adaptive"] == {"skipped":8}
    assert result["rows"][0]["failure"] == "invalid_draft"


def test_changes_and_abstentions_have_separate_denominators():
    def case(name, left, right):
        def answer(value):
            return dict(status="proposed" if value else "open", answer=value)
        return dict(id=name, shared=dict(draft=answer("A")),
                    arms=dict(static=answer(left), adaptive=answer(right)))

    rows = [case("correction","A","B"), case("regression","A","B"),
            case("uncertain","U","U"), case("missing",None,"A"), case("malformed","D","A")]
    summary = pilot.score(rows, dict(correction="B", regression="A", uncertain="U", missing="A", malformed="A"))
    assert summary["paired"] == 3
    assert summary["discordance"] == dict(both=1, neither=0, static_only=1, adaptive_only=1)
    assert summary["recovered_from_draft"] == dict(static=1, adaptive=2)
    assert summary["lost_from_draft"] == dict(static=0, adaptive=1)
    assert summary["outcomes"]["static"] == dict(proposed=3, open=1, invalid_choice=1)


@pytest.mark.parametrize(("outcome","change"), [("contradicts","replace_assumption"), ("supports","update")])
def test_revision_uses_observations_without_key(outcome, change):
    def controlled(role, system, prompt):
        report, usage = pilot.scripted(role, system, prompt)
        if report["source"] == "S2":
            report["answer"] = outcome
        return report, usage
    row = pilot.run_case(pilot.CASES[0], pilot.ARMS, controlled)
    assert row["plan"][1]["change"] == change
    assert row["plan"][1]["next"] == ("no_extra_agent" if outcome == "supports" else "evaluate_with_route_task")


def test_no_live_fallback_and_no_fabricated_usage(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No live preflight allowed")

    monkeypatch.setattr(pilot.inv, "prepare", forbidden)
    monkeypatch.delenv("PICO_REAL_BENCHMARK", raising=False)
    monkeypatch.setattr(sys,"argv",["run.py","--live","--run-id","blocked"])
    with pytest.raises(SystemExit):
        pilot.main()
    monkeypatch.setenv("PICO_REAL_BENCHMARK","1")
    monkeypatch.setenv("PICO_PROVIDER_BUDGET_CONFIG","unused")
    with pytest.raises(SystemExit):
        pilot.main()
    run = dict(seconds=1, failures={}, calls=dict(first=dict(attempts=1,tokens=dict(input_tokens=2,output_tokens=3))))
    assert pilot.resources([run])["token_totals"] == dict(input_tokens=2,output_tokens=3)
    run["calls"]["first"]["reused"] = True
    assert pilot.resources([run])["token_totals"] is None


def test_assessment_rejects_repeated_test():
    inputs = pilot.assessments(pilot.CASES[0], dict(answer="A", test="same"),
                               dict(answer="contradicts", quote="observable", test="same"))
    with pytest.raises(subprocess.CalledProcessError):
        pilot.bridge(inputs)
    assert len(json.loads((SCRIPT.parent/"key.json").read_text())) == len(pilot.CASES)


def test_positive_control_detects_an_arm_specific_change():
    def switch(role, system, prompt):
        report, usage = pilot.scripted(role, system, prompt)
        if '"decisions"' in prompt:
            report["answer"] = "B"
        return report, usage

    row = pilot.run_case(pilot.CASES[0], pilot.ARMS[::-1], switch)
    assert pilot.score([row], {row["id"]: "B"})["net_correct"] == 1
    assert pilot.score([row], {row["id"]: "A"})["net_correct"] == -1


def test_incomplete_preflight_makes_no_calls(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["run.py", "--live", "--run-id", "probe"])
    monkeypatch.setenv("PICO_REAL_BENCHMARK", "1")
    monkeypatch.setenv("PICO_PROFILE", "trio")
    for name in ("PICO_PROVIDER_BUDGET_CONFIG", "PICO_AGGREGATE_BUDGET_LEDGER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(pilot.inv, "prepare", lambda: ({}, {"gemini": "unavailable"}))
    monkeypatch.setattr(pilot.inv, "invoke", lambda *_: pytest.fail("No incomplete team"))
    assert pilot.main() == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"


def test_specialist_contrast_and_learning_guards(monkeypatch):
    monkeypatch.setattr(pilot, "CASES", pilot.CASES[:1])
    prompts = []

    def spy(role, system, prompt):
        prompts.append((system, prompt))
        report, usage = pilot.scripted(role, system, prompt)
        if '"extra_report"' in prompt:
            report["answer"] = "B"
        return report, usage

    control = pilot.compare(spy, specialist=True, reverse=True)
    assert len(prompts) == 11
    assert sum('"extra_report"' in p for _, p in prompts) == 1
    assert all('"decisions"' not in p for s, p in prompts if "Adjudicate" not in s)
    assert control["rows"][0]["order"][0] == "adaptive"
    arms = control["rows"][0]["arms"]
    assert {r["first_pass_context"] for r in arms.values()} == {"source_only"}
    for role in ("codex", "claude", "gemini"):
        assert len({r["calls"][role]["dispatch_digest"] for r in arms.values()}) == 1
    assert len({r["calls"]["synthesis"]["dispatch_digest"] for r in arms.values()}) == 2
    fixture = dict(control, **pilot.provenance(True), mode="live", status="complete", run_id="fixture", reverse=True)
    fixture["summary"] = {}
    learned = pilot.learn([fixture], True)
    assert learned["mean_accuracy_delta"] == 1
    assert learned["recommendation"] == "hold"
    for invalid in [dict(fixture, mode="scripted_control"), dict(fixture, revision="other"),
                    dict(fixture, rows=[]), dict(fixture, reverse=False), dict(fixture, status="incomplete")]:
        with pytest.raises(ValueError):
            pilot.learn([invalid], True)
    with pytest.raises(ValueError):
        pilot.learn([fixture, dict(fixture, run_id="copy")], True)
    with pytest.raises(ValueError):
        pilot.learn([fixture])
    fixture["rows"][0]["arms"]["static"]["calls"]["codex"]["reused"] = True
    with pytest.raises(ValueError):
        pilot.learn([fixture], True)
