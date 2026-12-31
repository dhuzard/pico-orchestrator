"""Offline black-box tests at the discovery CLI and provider boundaries."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv
import investigation_pilot as pilot

QUESTION = "Which observation survives?"
TEXT = "The observation was repeated twice."
ROLES = ("codex", "claude", "gemini")
PEERS = {"codex": "opal-712", "claude": "jasper-394", "gemini": "basalt-028"}


def report(marker, request="none"):
    return dict(answer=marker, source="S1", quote=TEXT, occurrences="1",
                objection=f"Challenge {marker}", test=f"Retest {marker}",
                request=request, status="supported" if request == "none" else "insufficient")


@pytest.mark.parametrize("options", [{"review": True}, {"solo": True}, {"prior": ["draft-811"]}])
def test_discovery_rejects_nonblind_inputs_before_dispatch(options):
    with pytest.raises(ValueError):
        inv.investigate(QUESTION, {"S1": TEXT}, lambda *_: pytest.fail("unexpected provider call"),
                        discovery=True, **options)


def test_cli_blind_inputs_exclude_draft_memory_scores_and_answer_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path / "state"))
    repo = tmp_path / "project"
    repo.mkdir()
    draft, memory, score, key = "violet-832", "maple-146", "coral-905", "indigo-527"

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Pico", "-c",
                        "user.email=pico@example.org", *args], check=True)

    git("init", "-q")
    source = repo / "observations"
    source.write_text(TEXT)
    (repo / "evaluation.json").write_text(json.dumps({"score": score, "expected": key}))
    git("add", ".")
    git("commit", "-qm", "fixture")
    source.write_text(draft)
    monkeypatch.setattr(pilot, "CASES", (("fixture", QUESTION, [TEXT], key),))
    monkeypatch.setattr(inv, "prepare", lambda: ({}, {}))
    args = [inv.__file__, str(repo), "--source", source.name, "--question", QUESTION]

    def run(*flags):
        monkeypatch.setattr(sys, "argv", [*args, *flags])
        assert inv.main() == 0
        return json.loads(capsys.readouterr().out)

    # A real, matching record must exist, or an accidental recall would be invisible.
    monkeypatch.setattr(inv, "invoke", lambda *_: (report(memory), {}))
    assert run("--remember")["memory"]["status"] == "saved"
    assert memory in json.dumps(run("--recall")["records"])
    seen = []

    def provider(role, system, prompt, sessions):
        seen.append((role, system, prompt))
        return report(PEERS[role]), {"score": score}

    monkeypatch.setattr(inv, "invoke", provider)
    result = run("--discovery")
    assert result["status"] == "proposed" and "discovery" in result
    assert len(seen) == 4 and seen[-1][0] == "codex"
    assert {role for role, _, _ in seen[:3]} == set(ROLES)
    assert len({prompt for _, _, prompt in seen[:3]}) == 1
    for _, system, prompt in seen:
        for marker in (draft, memory, score, key):
            assert marker not in system + prompt
    for _, system, prompt in seen[:3]:
        assert json.loads(prompt) == {"question": QUESTION, "sources": {"S1": TEXT}, "available": {}}
        assert all(marker not in system + prompt for marker in PEERS.values())
    assert all(marker in seen[-1][2] for marker in PEERS.values())


def test_anonymous_synthesis_is_invariant_to_report_order_and_preserves_dissent():
    def run(order):
        answers = dict(zip(ROLES, order, strict=True))
        barrier = threading.Barrier(3)
        synthesis = []

        def provider(role, system, prompt):
            if "\nReports\n" in prompt:
                synthesis.append(prompt)
                return report("opal-712"), {}
            barrier.wait(timeout=5)
            return report(answers[role]), {}

        result = inv.investigate(QUESTION, {"S1": TEXT}, provider, discovery=True)
        assert result["answer"] == "opal-712"
        dissent = {role: value for role, value in answers.items() if value != result["answer"]}
        assert result["differing_answers"] == dissent
        assert result["graph"]["dissent"] == sorted(dissent)
        assert len(synthesis) == 1 and all(role not in synthesis[0] for role in ROLES)
        return result["packet"], synthesis[0]

    assert run(PEERS.values()) == run(reversed(PEERS.values()))


def test_reserve_union_is_blind_and_both_rounds_are_frozen():
    sources = {"S1": TEXT}
    reserve = {"S2": ("controls", "control-684"), "S3": ("counts", "count-409"),
               "S4": ("unused", "withheld-245")}
    requests = {"codex": "S3", "claude": "S2", "gemini": "S3"}
    first = {role: report(marker, requests[role]) for role, marker in PEERS.items()}
    second = {role: report(f"fresh-{i}") for i, role in enumerate(ROLES)}
    seen = []

    def provider(role, system, prompt):
        seen.append((role, system, prompt))
        if "\nReports\n" in prompt:
            # Previously returned dictionaries are owned by the provider.
            for item in second.values():
                item["answer"] = "post-hoc-103"
            sources["S1"] = "post-hoc-104"
            return report("fresh-0"), {}
        if json.loads(prompt)["available"]:
            return first[role], {}
        first[role]["objection"] = "post-hoc-105"
        return second[role], {}

    result = inv.investigate(QUESTION, sources, provider, reserve=reserve, discovery=True)
    assert result["status"] == "proposed" and len(seen) == 7
    initial = result["initial"]
    assert initial["requested"] == ["S2", "S3"] and initial["packet"] != result["packet"]
    for offset, record in ((0, initial), (3, result)):
        calls = seen[offset:offset + 3]
        assert {role for role, _, _ in calls} == set(ROLES)
        assert len({prompt for _, _, prompt in calls}) == 1
        assert record["packet"] == hashlib.sha256(calls[0][2].encode()).hexdigest()
        assert record["graph"]["packet"] == record["packet"]
        for _, system, prompt in calls:
            for marker in (*PEERS.values(), "fresh-", "post-hoc-"):
                assert marker not in system + prompt
    assert json.loads(seen[0][2]) == dict(question=QUESTION, sources={"S1": TEXT},
                                         available={"S2": "controls", "S3": "counts", "S4": "unused"})
    assert json.loads(seen[3][2]) == dict(question=QUESTION, available={},
                                         sources={"S1": TEXT, "S2": "control-684", "S3": "count-409"})
    assert all("withheld-245" not in system + prompt for _, system, prompt in seen)
    for i, role in enumerate(ROLES):
        assert initial["reports"][role] == report(PEERS[role], requests[role])
        assert result["reports"][role] == report(f"fresh-{i}")
        assert f"Challenge {PEERS[role]}" in seen[-1][2]
        assert f"fresh-{i}" in seen[-1][2]


@pytest.mark.parametrize("failure_at", ["first", "expanded", "synthesis"])
def test_failed_discovery_retains_valid_peers_without_fallback(failure_at):
    calls = []

    def provider(role, system, prompt):
        stage = ("synthesis" if "\nReports\n" in prompt else
                 "first" if json.loads(prompt)["available"] else "expanded")
        calls.append((stage, role))
        if stage == failure_at and role == ("codex" if stage == "synthesis" else "gemini"):
            raise inv.cli.Failed("AUDIT_AUTH_FAILED", "offline fixture")
        request = "S2" if stage == "first" and role == "claude" else "none"
        return report(PEERS[role], request), {}

    result = inv.investigate(QUESTION, {"S1": TEXT}, provider, discovery=True,
                             reserve={"S2": ("controls", "secondary record")})
    assert result["status"] == "blocked" and result["answer"] is None
    assert result["graph"]["target"] is None
    failed = "synthesis" if failure_at == "synthesis" else "gemini"
    assert result["failures"] == {failed: "AUDIT_AUTH_FAILED"}
    assert set(result["reports"]) == set(ROLES) - {failed}
    assert len(calls) == {"first": 3, "expanded": 6, "synthesis": 7}[failure_at]
    if failure_at != "first":
        assert set(result["initial"]["reports"]) == set(ROLES)
