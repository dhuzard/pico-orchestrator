"""Independent, offline regression cases for the lab's scientific method contract.

These scripted observations check the state machine, not model accuracy or
scientific truth. No expected disposition or previous answer is sent as a
provider input. All evidence is fictional text produced for these tests.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv
from investigation_recovery import digest


QUESTION = "Which mechanism remains consistent with the cabinet record?"
ANCHOR = "Cabinet fragments were sealed before inspection."
SOURCE = ANCHOR + "\nindigo chip\nindigo chip\namber streak\n"
ALPHA = "mechanism alpha remains consistent"
HYPOTHESES = [
    {"id": "control", "answer": "background alone", "description": "baseline inscription cedar-751"},
    {"id": "alpha", "answer": ALPHA, "description": "rival inscription aspen-826"},
    {"id": "beta", "answer": "mechanism beta", "description": "rival inscription juniper-914"},
    {"id": "gamma", "answer": "mechanism gamma", "description": "rival inscription birch-624"},
]
IDS = [h["id"] for h in HYPOTHESES]


def count(test_id, quote, predictions, *, source="S1", effort="low"):
    return {"id": test_id, "effort": effort, "operation": "count", "sources": [source],
            "quote": quote, "predictions": dict(zip(IDS, predictions, strict=True))}


def plan(*tests):
    return {"version": 1, "baseline": "control", "hypotheses": deepcopy(HYPOTHESES),
            "tests": list(tests)}


def two_checks():
    # Both tests initially have a worst case of two survivors. The first is
    # cheaper; the second is only conclusive conditional on its outcome.
    return plan(count("split", "indigo chip", [0, 2, 2, 1]),
                count("disambiguate", "amber streak", [0, 1, 0, 1], effort="medium"))


def report(answer=ALPHA):
    return {"answer": answer, "source": "S1", "quote": ANCHOR, "occurrences": "1",
            "objection": "One cabinet record cannot establish a causal mechanism.",
            "test": "Replicate the inspection with a separate cabinet.", "status": "supported",
            "request": "none"}


def scripted(*_args):
    return report(), {}


def run(spec, *, sources=None, budget=6, call=scripted, **kwargs):
    return inv.investigate(QUESTION, {"S1": SOURCE} if sources is None else sources,
                           call, discovery=True, lab=spec, lab_budget=budget, **kwargs)


def forbidden(*_args, **_kwargs):
    pytest.fail("unexpected provider call")


def test_two_checks_reduce_rivals_conditionally_without_erasing_failures():
    result = run(two_checks())
    lab = result["lab"]
    assert [row["id"] for row in lab["executed"]] == ["split", "disambiguate"]
    first, second = lab["executed"]
    assert first["outcome"] == 2 and set(first["survivors"]) == {"alpha", "beta"}
    assert set(first["failed"]) == {"control", "gamma"}
    assert second["outcome"] == 1 and second["survivors"] == ["alpha"]
    assert second["failed"] == ["beta"]
    assert lab["survivors"] == ["alpha"] and set(lab["failed"]) == {"control", "beta", "gamma"}
    assert lab["stop"] == "one_consistent"
    assert first["evidence"] != second["evidence"]
    # This is consistency of supplied categorical predictions, not proof of
    # the scientific explanation. It is not a new independent model verdict.
    assert result["status"] == "proposed" and result["answer"] == ALPHA
    assert {h["id"] for h in lab["precommit"]["plan"]["hypotheses"]} == set(IDS)


def test_minimax_precedes_effort_and_lexical_tie_break_and_ignores_nondiscriminating():
    spec = plan(count("a_cheap", "amber streak", [0, 1, 0, 1]),
                count("a_all_same", "indigo chip", [2, 2, 2, 2]),
                count("a_expensive", "indigo chip", [0, 2, 1, 3], effort="high"),
                count("z_tie", "indigo chip", [0, 2, 1, 3], effort="medium"),
                count("b_tie", "indigo chip", [0, 2, 1, 3], effort="medium"))
    lab = run(spec)["lab"]
    assert [row["id"] for row in lab["executed"]] == ["b_tie"]
    assert lab["survivors"] == ["alpha"] and lab["stop"] == "one_consistent"
    assert {row["id"] for row in lab["proposed"]} == {row["id"] for row in spec["tests"]}


@pytest.mark.parametrize("budget", [0, 1])
def test_budget_exhaustion_preserves_unresolved_rivals_and_withholds_answer(budget):
    result = run(two_checks(), budget=budget)
    lab = result["lab"]
    assert lab["stop"] == "budget" and len(lab["executed"]) == budget
    assert set(lab["survivors"]) == (set(IDS) if budget == 0 else {"alpha", "beta"})
    assert set(lab["failed"]) == (set() if budget == 0 else {"control", "gamma"})
    assert result["answer"] is None and result["status"] != "proposed"


def test_nondiscriminating_proposal_is_not_executed_and_not_confirmation():
    result = run(plan(count("all_same", "indigo chip", [2, 2, 2, 2])))
    lab = result["lab"]
    assert lab["stop"] == "no_useful_test" and not lab["executed"]
    assert set(lab["survivors"]) == set(IDS) and not lab["failed"]
    assert [row["id"] for row in lab["proposed"]] == ["all_same"]
    assert result["answer"] is None and result["status"] != "proposed"


def test_unexpected_observation_reopens_question_and_retains_all_rejected_alternatives():
    # The actual count is zero. It is outside *all* precommitted predictions;
    # zero is a valid observation, not an unavailable test or positive support.
    result = run(plan(count("missing_marker", "vermillion residue", [1, 2, 3, 4])))
    lab = result["lab"]
    assert lab["stop"] == "none_fit" and not lab["survivors"]
    assert set(lab["failed"]) == set(IDS)
    assert len(lab["executed"]) == 1 and lab["executed"][0]["outcome"] == 0
    assert set(lab["executed"][0]["failed"]) == set(IDS)
    assert result["status"] == "open" and result["answer"] is None


@pytest.mark.parametrize("alias_source", [False, True])
def test_renamed_checks_and_identical_source_copies_do_not_create_new_evidence(alias_source):
    source_id = "S2" if alias_source else "S1"
    spec = plan(count("a_split", "indigo chip", [0, 2, 2, 1]),
                count("b_repeat", "indigo chip", [1, 0, 2, 1], source=source_id))
    sources = {"S1": SOURCE, "S2": SOURCE} if alias_source else {"S1": SOURCE}
    result = run(spec, sources=sources)
    lab = result["lab"]
    assert lab["stop"] == "repeated_evidence"
    assert [row["id"] for row in lab["executed"]] == ["a_split"]
    assert set(lab["survivors"]) == {"alpha", "beta"}
    assert set(lab["failed"]) == {"control", "gamma"}
    assert result["answer"] is None


def test_unavailable_comparison_is_inconclusive_not_a_negative_measurement():
    spec = plan(count("a_split", "indigo chip", [0, 2, 2, 1]),
                {"id": "b_compare", "effort": "medium", "operation": "compare", "sources": ["S1"],
                 "predictions": dict(zip(IDS, ["one", "one", "two", "two"], strict=True))})
    result = run(spec)
    lab = result["lab"]
    assert [row["id"] for row in lab["executed"]] == ["a_split", "b_compare"]
    check = lab["executed"][1]
    assert check["status"] == "inconclusive" and check["outcome"] is None and not check["failed"]
    assert set(check["survivors"]) == {"alpha", "beta"}
    assert set(lab["failed"]) == {"control", "gamma"} and lab["stop"] == "no_useful_test"
    assert result["answer"] is None


def test_one_consistent_rival_cannot_replace_the_original_synthesized_answer():
    # A deterministic count cannot transform the matched alternative's
    # explanatory prose into a new supported synthesis.
    result = run(two_checks(), call=lambda *_: (report("mechanism beta"), {}))
    assert result["lab"]["survivors"] == ["alpha"]
    assert result["lab"]["stop"] == "one_consistent"
    assert result["answer"] is None and result["status"] != "proposed"


@pytest.mark.parametrize("invalid", ["baseline", "missing_prediction", "extra_prediction", "duplicate_hypothesis",
                                     "duplicate_test", "unknown_source", "bool_prediction", "negative_count",
                                     "generated_operation", "extra_code"])
def test_invalid_or_unapproved_plan_rejected_before_provider_dispatch(invalid, tmp_path):
    spec = two_checks()
    marker = tmp_path / "unapproved.txt"
    payload = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    test = spec["tests"][0]
    if invalid == "baseline":
        spec["baseline"] = "absent"
    elif invalid == "missing_prediction":
        del test["predictions"]["beta"]
    elif invalid == "extra_prediction":
        test["predictions"]["outside_rivals"] = 2
    elif invalid == "duplicate_hypothesis":
        spec["hypotheses"].append(deepcopy(spec["hypotheses"][0]))
    elif invalid == "duplicate_test":
        spec["tests"].append(deepcopy(test))
    elif invalid == "unknown_source":
        test["sources"] = ["S9"]
    elif invalid == "bool_prediction":
        test["predictions"]["alpha"] = True
    elif invalid == "negative_count":
        test["predictions"]["alpha"] = -1
    elif invalid == "generated_operation":
        test["operation"] = payload
    elif invalid == "extra_code":
        test["code"] = payload
    with pytest.raises(ValueError):
        run(spec, call=forbidden)
    assert not marker.exists()


def test_code_like_text_in_approved_count_stays_data(tmp_path):
    marker = tmp_path / "must-not-be-created"
    quote = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    result = run(plan(count("data_only", quote, [0, 1, 2, 3])),
                 sources={"S1": SOURCE + quote + "\n"})
    assert result["lab"]["executed"][0]["outcome"] == 1
    assert result["lab"]["survivors"] == ["alpha"]
    assert not marker.exists()


def test_plan_and_sources_are_committed_before_any_provider_call_and_detached_from_caller(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    sources = {"S1": SOURCE}
    spec = two_checks()
    frozen = deepcopy(spec)
    binding = inv.identity(QUESTION, sources, discovery=True, lab=spec, lab_budget=6)
    seen = []
    with inv.checkpoint("precommit", binding) as journal:
        def call(role, system, prompt):
            # The journal must already contain a plan before even the first
            # blind investigator, and no operator plan should enter prompts.
            assert "run/lab/plan" in json.loads(journal.path.read_text())["steps"]
            seen.append((role, system, prompt))
            for h in frozen["hypotheses"]:
                assert h["description"] not in system + prompt
            spec["tests"][0]["predictions"]["alpha"] = 999
            sources["S1"] = ANCHOR + "\nother record"
            return report(), {}

        result = run(spec, sources=sources, call=call, journal=journal)
    lab = result["lab"]
    assert len(seen) == 4 and lab["survivors"] == ["alpha"]
    assert lab["precommit_sha256"] == digest(lab["precommit"])
    assert lab["precommit"]["plan"] == frozen
    assert hashlib.sha256(SOURCE.encode()).hexdigest() in json.dumps(lab["precommit"])
    assert lab["executed"][0]["outcome"] == 2
    for _, system, prompt in seen[:3]:
        assert ALPHA not in system + prompt


def test_resume_preserves_failed_rivals_and_original_budget_and_rejects_changed_source(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    sources, spec = {"S1": SOURCE}, two_checks()
    binding = inv.identity(QUESTION, sources, discovery=True, lab=spec, lab_budget=1)
    with inv.checkpoint("resume", binding) as journal:
        original = run(spec, sources=sources, budget=1, journal=journal)
    with inv.checkpoint("resume", binding) as journal:
        resumed = run(spec, sources=sources, budget=1, journal=journal, call=forbidden)
    assert original["lab"] == resumed["lab"]
    assert original["answer"] is None and set(resumed["lab"]["failed"]) == {"control", "gamma"}
    changed = {"S1": SOURCE.replace("amber streak", "vermillion residue")}
    with pytest.raises(ValueError), inv.checkpoint("resume", inv.identity(QUESTION, changed, discovery=True,
                                                                           lab=spec, lab_budget=1)):
        pass
    # Even embedded callers mistaking an old checkpoint identity for current
    # inputs must not reuse observations on a changed source.
    with inv.checkpoint("resume", binding) as journal, pytest.raises(ValueError):
        run(spec, sources=changed, budget=1, journal=journal, call=forbidden)
    with pytest.raises(ValueError), inv.checkpoint("resume", inv.identity(QUESTION, sources, discovery=True,
                                                                           lab=spec, lab_budget=2)):
        pass


def test_approved_comparison_uses_exact_rates_not_event_counts():
    question = "Which group had the higher withdrawal rate?"
    sources = {"S1": "Harbor: 3 withdrawals among 20.", "S2": "Ridge: 9 withdrawals among 90."}
    spec = plan({"id": "rate", "operation": "compare", "effort": "low", "sources": ["S1", "S2"],
                 "predictions": dict(zip(IDS, ["tie", "harbor", "ridge", "ridge"], strict=True))})
    spec["hypotheses"][1]["answer"] = "Harbor"
    spec["hypotheses"][2]["answer"] = "Ridge"

    def compare_report(*_):
        value = report("Harbor")
        value["quote"] = sources["S1"]
        return value, {}

    result = inv.investigate(question, sources, compare_report, discovery=True, lab=spec)
    observed = result["lab"]["executed"][0]
    assert observed["outcome"] == "harbor" and observed["status"] == "observed"
    assert observed["survivors"] == ["alpha"]
    assert result["claim_check"]["status"] == "verified"
    assert result["answer"] == "Harbor"


def test_lab_does_not_promote_a_blocked_upstream_investigation_or_substitute_provider():
    calls = []

    def blocked(role, system, prompt):
        calls.append(role)
        if role == "gemini":
            raise inv.cli.Failed("AUDIT_AUTH_FAILED", "offline test")
        return report(), {}

    result = run(two_checks(), call=blocked)
    assert result["status"] == "blocked" and result["answer"] is None
    assert sorted(calls) == ["claude", "codex", "gemini"]
    assert result["failures"] == {"gemini": "AUDIT_AUTH_FAILED"}


def test_interruption_after_first_check_preserves_observations_and_eliminated_rivals(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    sources, spec = {"S1": SOURCE}, two_checks()
    binding = inv.identity(QUESTION, sources, discovery=True, lab=spec, lab_budget=6)
    with inv.checkpoint("interrupted", binding) as journal:
        save = journal.save

        def interrupted(step, record):
            save(step, record)
            if step == "run/lab/progress" and len(record["executed"]) == 1:
                raise KeyboardInterrupt

        monkeypatch.setattr(journal, "save", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run(spec, sources=sources, journal=journal)
        initial = deepcopy(journal.state["steps"]["run/lab/progress"]["executed"])
    assert len(initial) == 1 and set(initial[0]["failed"]) == {"control", "gamma"}
    with inv.checkpoint("interrupted", binding) as journal:
        resumed = run(spec, sources=sources, journal=journal, call=forbidden)
    assert resumed["lab"]["executed"][:1] == initial
    assert resumed["lab"]["survivors"] == ["alpha"]
    assert set(resumed["lab"]["failed"]) == {"control", "gamma", "beta"}
    assert len(resumed["lab"]["executed"]) == 2


@pytest.mark.parametrize("corruption", ["observation", "survivors", "evidence", "premature_stop"])
def test_resume_rejects_rewritten_experimental_history(tmp_path, monkeypatch, corruption):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    sources, spec = {"S1": SOURCE}, two_checks()
    binding = inv.identity(QUESTION, sources, discovery=True, lab=spec, lab_budget=6)
    with inv.checkpoint("tampered", binding) as journal:
        run(spec, sources=sources, journal=journal)
        progress = journal.state["steps"]["run/lab/progress"]
        first = progress["executed"][0]
        if corruption == "observation":
            first["outcome"] = 1
        elif corruption == "survivors":
            first["survivors"] = ["gamma"]
        elif corruption == "evidence":
            first["evidence"] = "a" * 64
        elif corruption == "premature_stop":
            progress["executed"] = progress["executed"][:1]
            progress["stop"] = "one_consistent"
        journal.write()
    with inv.checkpoint("tampered", binding) as journal, pytest.raises(ValueError):
        run(spec, sources=sources, journal=journal, call=forbidden)


def test_cli_lab_preview_and_blind_dispatch_exclude_unapproved_data_and_private_history(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path / "state"))
    repo = tmp_path / "checkout"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Pico", "-c",
                        "user.email=pico@example.org", *args], check=True)

    source = repo / "record.txt"
    source.write_text(SOURCE)
    holdout = "withheld-key-slate-725"
    previous = "earlier-answer-topaz-814"
    dirty = "uncommitted-observation-flint-925"
    (repo / "evaluation.json").write_text(json.dumps({"expected": holdout}))
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "independent fixture")
    source.write_text(dirty)
    spec = two_checks()
    plan_path = tmp_path / "operator-plan.json"
    plan_path.write_text(json.dumps(spec))
    base_args = [inv.__file__, str(repo), "--question", QUESTION, "--source", source.name]

    def cli(*flags, expected=0):
        monkeypatch.setattr(sys, "argv", [*base_args, *flags])
        assert inv.main() == expected
        return json.loads(capsys.readouterr().out)

    monkeypatch.setattr(inv, "prepare", lambda: ({}, {}))
    monkeypatch.setattr(inv, "invoke", lambda *_: (report(previous), {}))
    assert cli("--remember")["memory"]["status"] == "saved"
    assert previous in json.dumps(cli("--recall"))

    flags = ("--discovery", "--lab", str(plan_path))
    monkeypatch.setattr(inv, "prepare", forbidden)
    monkeypatch.setattr(inv, "invoke", forbidden)
    preview = cli(*flags, "--preview")
    assert preview["status"] == "preview"

    calls = []

    def provider(role, system, prompt, sessions):
        calls.append((role, system, prompt))
        return report(), {}

    monkeypatch.setattr(inv, "prepare", lambda: ({}, {}))
    monkeypatch.setattr(inv, "invoke", provider)
    result = cli(*flags)
    assert result["lab"]["survivors"] == ["alpha"]
    assert len(calls) == 4
    for _, system, prompt in calls:
        for marker in (holdout, previous, dirty, *(h["description"] for h in spec["hypotheses"])):
            assert marker not in system + prompt
    for _, system, prompt in calls[:3]:
        assert ALPHA not in system + prompt
        assert json.loads(prompt) == {"question": QUESTION, "sources": {"S1": SOURCE}, "available": {}}


def test_resume_rejects_rewritten_predictions_even_if_checkpoint_hash_is_recomputed(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    sources, spec = {"S1": SOURCE}, two_checks()
    binding = inv.identity(QUESTION, sources, discovery=True, lab=spec, lab_budget=6)
    with inv.checkpoint("rewritten-plan", binding) as journal:
        run(spec, sources=sources, journal=journal)
        record = journal.state["steps"]["run/lab/plan"]
        record["precommit"]["plan"]["tests"][0]["predictions"]["alpha"] = 999
        record["precommit_sha256"] = digest(record["precommit"])
        journal.write()
    with inv.checkpoint("rewritten-plan", binding) as journal, pytest.raises(ValueError):
        run(spec, sources=sources, journal=journal, call=forbidden)


def test_same_declared_data_family_is_not_replication_even_when_record_text_differs():
    spec = plan(count("a_split", "indigo chip", [0, 2, 2, 1]),
                count("b_same_family", "indigo chip", [1, 0, 2, 1], source="S2"))
    result = run(spec, sources={"S1": SOURCE, "S2": "Copy of cabinet manifest:\n" + SOURCE},
                 origins={"S1": ["cabinet-cohort"], "S2": ["cabinet-cohort"]})
    assert result["lab"]["stop"] == "repeated_evidence"
    assert [row["id"] for row in result["lab"]["executed"]] == ["a_split"]
    assert set(result["lab"]["survivors"]) == {"alpha", "beta"}
    assert result["answer"] is None


@pytest.mark.parametrize("release", [False, True])
def test_unused_reserve_remains_unevaluated_until_released(release):
    reserve_text = "Secondary cabinet record. cobalt shard\ncobalt shard\n"
    spec = plan(count("reserve_only", "cobalt shard", [0, 2, 1, 3], source="S2"))
    calls = []

    def provider(role, system, prompt):
        calls.append((role, system, prompt))
        value = report()
        if "\nReports\n" not in prompt and json.loads(prompt)["available"] and release:
            value.update(status="insufficient", request="S2")
        return value, {}

    result = run(spec, call=provider, reserve={"S2": ("secondary observations", reserve_text)})
    lab = result["lab"]
    assert [row["id"] for row in lab["proposed"]] == ["reserve_only"]
    if release:
        assert len(calls) == 7
        assert [row["id"] for row in lab["executed"]] == ["reserve_only"]
        assert lab["executed"][0]["outcome"] == 2 and lab["survivors"] == ["alpha"]
    else:
        assert len(calls) == 4 and not lab["executed"] and lab["stop"] == "no_useful_test"
        assert set(lab["survivors"]) == set(IDS) and result["answer"] is None
        assert all(reserve_text not in system + prompt for _, system, prompt in calls)
    for _, system, prompt in calls[:3]:
        assert reserve_text not in system + prompt
