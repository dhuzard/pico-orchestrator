"""Three-model invariants, independent of signed-in accounts."""
import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import parent_orchestration as parent  # noqa: E402
import pico_trio as trio  # noqa: E402
import routing_engine as engine  # noqa: E402

FIXTURES = engine.load_yaml(ROOT / "tests/routing-cases.yaml")
CASES = FIXTURES["cases"] + FIXTURES["override_cases"]


@pytest.fixture(scope="module")
def policies():
    baseline = engine.load_policy_assets(ROOT)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PICO_PROFILE", "trio")
        profile = engine.load_policy_assets(ROOT)
    return baseline, profile


def route(case, assets):
    project = case.get("project_routing")
    resolved = engine.resolve_route(case["task"], assets.policy, project, assets.task_schema)
    return engine.build_result(resolved, assets.policy, project, assets.execution_plan_schema)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_trio_keeps_risk_floors_and_adds_independent_reviews(case, policies):
    original, profile = policies
    prior, current = route(case, original), route(case, profile)
    assert "execution_profile" not in prior
    assert current["execution_profile"] == "trio"
    # The fixture's base match precedes built-in path floors. Compare the effective decisions.
    assert prior["selected_route"] == current["selected_route"]
    if case["id"] == "case-17-config-edit":
        assert current["selected_route"] == "CODEX_CLAUDE_CODEX"  # .pi/autonomy.yaml
    assert prior["classification"] == current["classification"]
    assert not engine.validate_route_task_result(current, profile)
    before, after = [r["execution_plan"]["steps"] for r in (prior, current)]
    assert len(after) == len(before) + 2
    for old, new in zip(before, after[:-2], strict=True):
        for key in ("role", "independent_review", "intent", "mutation_permission", "fresh_context"):
            assert old[key] == new[key]
        assert new["family"] == "codex"
        assert new["id"] == ("codex_worker" if old["role"] == "worker" else old["id"])
    assert [s["family"] for s in after[-2:]] == ["claude", "gemini"]
    assert after[-1]["depends_on"] == after[-2]["depends_on"]
    for peer in after[-2:]:
        assert peer["independent_review"] and peer["fresh_context"]
        assert peer["mutation_permission"] == "forbidden"
        assert "codex_worker" in peer["depends_on"]
    for family, model in (("gemini", "google/gemini-4-neon-high"), ("claude", "anthropic/claude-opus-5-6"),
                          ("codex", "openai-codex/gpt-6.3-astra")):
        bindings = current["backend_bindings"][family]["capacity_models"]
        assert {tier["model"] for tier in bindings.values()} == {model}


def test_profile_cannot_change_or_silently_lose_a_reviewer(policies, monkeypatch):
    baseline, profile = policies
    result = route(CASES[0], profile)
    assert engine.validate_route_task_result(result, baseline)
    assert engine.validate_route_task_result(route(CASES[0], baseline), profile)
    tampered = copy.deepcopy(result)
    tampered["execution_plan"]["steps"].pop()
    assert engine.validate_route_task_result(tampered, profile)
    tampered = copy.deepcopy(result)
    tampered["backend_bindings"]["gemini"]["tool"] = "ClaudeWorker"
    assert engine.validate_route_task_result(tampered, profile)
    with pytest.raises(engine.NoAvailableRouteError):
        engine.resolve_route(CASES[0]["task"], profile.policy, None, profile.task_schema, [result["selected_route"]])
    monkeypatch.setenv("PICO_PROFILE", "typo")
    with pytest.raises(engine.RoutingAssetError):
        engine.execution_profile()


def test_current_epoch_requires_observed_steps():
    phase = {"id": "T", "route": "CODEX", "status": "in_progress", "escalations": [{"to_route": "CODEX_CLAUDE_CODEX"}],
             "workers": []}
    for step in ("codex_specifier", "codex_worker", "codex_reviewer", "claude_reviewer", "gemini_reviewer"):
        phase["workers"].append({"step_id": step, "status": "completed", "route_epoch": 1, "auto_recorded": True})
    assert not parent._missing_reviews([phase], "trio")
    phase["workers"][0]["route_epoch"] = 0
    phase["workers"][-1].pop("auto_recorded")
    assert set(parent._missing_reviews([phase], "trio")) == {"T:codex_specifier", "T:gemini_reviewer"}


def test_repairs_retain_specification_and_usage_but_require_fresh_reviews_and_progress():
    steps = ("codex_specifier", "codex_worker", "codex_reviewer", "claude_reviewer", "gemini_reviewer")
    workers = [{"step_id": step, "status": "completed", "route_epoch": 1, "auto_recorded": True} for step in steps]
    old = {"step_id": "codex_worker", "status": "completed", "route_epoch": 0}
    phase = {"id": "T", "route": "CODEX", "status": "in_progress", "escalations": [{"to_route": "CODEX_CLAUDE_CODEX"}],
             "workspace_bound": True, "workers": [old, *workers], "reviewed_epoch": 1}
    run = {"phases": [phase], "execution_profile": "trio", "repair_limit": 2, "usage": {"input_tokens": 123}}
    event = {"phase": "T", "revision": "a" * 64}

    def refused(code):
        before = copy.deepcopy(run)
        with pytest.raises(parent.ParentRunError) as exc:
            parent._repair_round(run, event)
        assert exc.value.error_code == code
        assert run == before

    def complete():
        for worker in workers[1:]:
            worker.update(status="completed", auto_recorded=True)

    phase["workspace_bound"] = False
    refused("REPAIR_NOT_READY")
    phase["workspace_bound"] = True
    parent._repair_round(run, event)
    assert phase["repairs_used"] == 1 and "reviewed_epoch" not in phase
    assert old["status"] == workers[0]["status"] == "completed" and workers[0]["auto_recorded"]
    assert run["usage"]["input_tokens"] == 123
    assert all(w["status"] == "not_started" and "auto_recorded" not in w for w in workers[1:])
    refused("REPAIR_NOT_READY")
    complete()
    refused("REPAIR_NO_PROGRESS")
    event["revision"] = "b" * 64
    parent._repair_round(run, event)
    complete()
    event["revision"] = "c" * 64
    refused("REPAIRS_EXHAUSTED")


def test_cli_probe_requires_subscription_and_exact_model(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PICO_PROFILE", "trio")
    monkeypatch.setenv("GEMINI_API_KEY", "excluded")
    agy = tmp_path / "agy"
    agy.write_text('#!/bin/sh\ntest -z "$GEMINI_API_KEY" || exit 1\necho gemini-4-neon-high-preview\n')
    agy.chmod(0o755)
    with pytest.raises(ValueError):
        trio.launch_pin()
    agy.write_text(agy.read_text().replace("-preview", "   Neon High"))
    pin = json.loads(trio.launch_pin())
    assert pin == trio.agy_identity()
    agy.write_text("#!/bin/sh\nexit 1\n")
    assert pin != trio.agy_identity()
    monkeypatch.setattr(trio, "_probe", lambda _, **kwargs: '{"loggedIn":true,"authMethod":"api_key"}')
    assert not trio.claude_subscription("claude")
