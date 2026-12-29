"""Offline investigation graph and scientific memory regressions."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import investigate as inv
from scientific_memory import memory

SOURCES = {"S1": "Observation in Lyon.", "S2": "Measurement in Paris.", "S3": "Record in Berlin."}


def report(sid, text, **updates):
    return dict(dict(answer="A", source=sid, quote=text, occurrences="1", status="supported",
                     objection="Check overlap", test="Compare subject IDs", request="none"), **updates)


def run(sources=SOURCES, origins=None, changes=None):
    def call(role, system, prompt):
        actor = "synthesis" if "Adjudicate" in system else role
        sid = {"codex":"S1", "claude":"S2", "gemini":"S3", "synthesis":"S1"}[actor]
        return report(sid, sources[sid], **(changes or {}).get(actor, {})), {}
    return inv.investigate("Question", sources, call, origins=origins)


def target(graph):
    return graph["nodes"][graph["target"]]


def test_claim_links_include_dissent_checks_and_untested_objections():
    g = run(changes={"claude":{"answer":"B"}})["graph"]
    assert g["classification"] == "divergent_answers"
    assert g["dissent"] == ["claude"]
    assert target(g)["cited_sources"] == ["S1", "S3"]
    assert all(e["start"] in g["nodes"] and e["end"] in g["nodes"] for e in g["edges"])
    assert len([n for n in g["nodes"].values() if n["kind"] == "claim"]) == 2
    assert g["nodes"]["test-claude"]["kind"] == "proposed_test"
    assert g["nodes"]["objection-claude"]["text"] == "Check overlap"
    assert sum(e["relation"] == "considers" for e in g["edges"]) == 3


def test_unknown_is_not_independent_and_synthesis_cannot_add_support():
    g = run()["graph"]
    assert target(g)["lineage"] == "unknown"
    assert g["classification"] == "provisional"
    g = run(changes={"synthesis":{"answer":"B"}})["graph"]
    assert target(g)["families"] == 0
    assert target(g)["classification"] == "unsubstantiated"


def test_overlapping_cohorts_collapse_transitively_and_duplicate_excerpts_merge():
    origins = inv.evidence.origins_for(SOURCES, [("S1","x"), ("S2","x"), ("S2","y"), ("S3","y")])
    assert target(run(origins=origins)["graph"])["families"] == 1
    distinct = {sid: [sid] for sid in SOURCES}
    assert run(origins=distinct)["graph"]["classification"] == "multiple_declared_origins"
    copied = dict(SOURCES, S2="From another paper: " + SOURCES["S1"], S3=SOURCES["S1"])
    assert target(run(copied, distinct)["graph"])["families"] == 1
    with pytest.raises(ValueError):
        inv.evidence.origins_for(SOURCES, [("S9","x")])


@pytest.mark.parametrize(("changes","expected"), [
    ({"claude":{"status":"insufficient"}}, "unresolved"),
    ({"claude":{"occurrences":"2"}}, "citation_failed"),
    ({"claude":{"quote":"absent quote"}}, "blocked"),
])
def test_failure_never_promoted_to_supported(changes, expected):
    result = run(changes=changes)
    assert result["answer"] is None
    assert result["graph"]["classification"] == expected


@pytest.mark.parametrize(("answer","expected"), [("A","calculation_contradicted"), ("B","calculation_verified")])
def test_calculation_tracks_both_sources(answer, expected):
    sources = {"S1":"A: 12 withdrawals among 120.", "S2":"B: 8 withdrawals among 40."}
    g = inv.investigate("Which group had a higher rate?", sources,
                        lambda *_: (report("S1", sources["S1"], answer=answer), {}))["graph"]
    assert g["classification"] == expected
    assert {e["end"] for e in g["edges"] if e["relation"] == "uses"} == set(sources)
    assert target(g)["families"] == 1


def test_scientific_memory_is_scoped_bounded_and_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    args = (tmp_path, "Question", SOURCES, {})
    result = run()
    assert memory(*args, save=result)["status"] == "saved"
    assert memory(*args, save=result)["status"] == "unchanged"
    assert memory(tmp_path/"other", *args[1:])["status"] == "missing"
    assert memory(tmp_path, "Question", SOURCES, {"S1":["changed"]}) == {
        "status":"stale", "reason":"Manifest or declared lineage changed"}
    with pytest.raises(ValueError):
        memory(*args, save=dict(result, status="blocked"))
    for i in range(18):
        memory(*args, save=run(changes={"claude":{"test":str(i)}}))
    assert len(memory(*args)["records"]) == 16
    path = next(tmp_path.rglob("history.json"))
    assert not path.stat().st_mode & 0o077
    path.write_text("{}")
    with pytest.raises(ValueError):
        memory(*args)
    memory(*args, forget=True)
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError):
        memory(*args, save=result)


def test_cli_recall_across_processes_invalidation_and_erasure(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path/"state"))
    repo = tmp_path / "project"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git","-C",str(repo),"-c","user.name=Pico","-c","user.email=pico@example.org",
                        *args], check=True)

    git("init","-q")
    source = repo / "data"
    source.write_text(SOURCES["S1"])
    git("add","data")
    git("commit","-qm","first")
    base = [inv.__file__,str(repo),"--question","Question"]
    args = [*base,"--source","data","--origin","S1","study"]
    monkeypatch.setattr(inv, "prepare", lambda: ({}, {}))
    monkeypatch.setattr(inv, "invoke", lambda *_: (report("S1", SOURCES["S1"]), {}))
    monkeypatch.setattr(sys,"argv",[*args,"--remember"])
    previous = os.environ.get("PICO_PROFILE")
    assert inv.main() == 0
    assert os.environ.get("PICO_PROFILE") == previous
    saved = json.loads(capsys.readouterr().out)
    assert saved["memory"]["status"] == "saved"
    assert SOURCES["S1"] not in next(tmp_path.rglob("history.json")).read_text()
    monkeypatch.setenv("PICO_PROVIDER_BUDGET_CONFIG","offline-only")

    def offline(command, code=0):
        proc = subprocess.run([sys.executable,*command], capture_output=True, text=True)
        assert proc.returncode == code, proc.stderr
        return json.loads(proc.stdout)

    recalled = offline([*args,"--recall"])
    assert recalled["records"][0]["graph"] == saved["graph"]
    assert set(recalled["records"][0]["models"]) == set(inv.ROLES)
    source.write_text("New record")
    git("commit","-qam","changed")
    assert offline([*args,"--recall"],2)["status"] == "stale"
    assert offline([*base,"--forget-memory"])["status"] == "forgotten"
    assert offline([*args,"--recall"],2)["status"] == "missing"


def test_synthesis_sees_dependence_but_no_origin_labels_or_votes():
    def reply(role, system, prompt):
        assert "cohort-private" not in prompt
        if "Adjudicate" in system:
            opinions = json.loads(prompt.split("\nReports\n")[1])
            assert {r["source_family"] for r in opinions} == {"S1"}
            assert all("role" not in r for r in opinions)
        else:
            assert "source_family" not in prompt
        sid = {"codex":"S1","claude":"S2","gemini":"S3"}[role]
        return report(sid, SOURCES[sid]), {}
    result = inv.investigate("Q", SOURCES, reply, origins={s:["cohort-private"] for s in SOURCES})
    assert result["status"] == "proposed"
    assert sum(e["relation"] == "shared_origin" for e in result["graph"]["edges"]) == 2


def test_expansion_remembers_first_round_without_unused_reserve():
    def reply(role, system, prompt):
        assert "never transmitted" not in prompt
        if "controls" in prompt:
            return report("S1", SOURCES["S1"], request="S2", status="insufficient"), {}
        return report("S2", SOURCES["S2"]), {}
    result = inv.investigate("Q", {"S1":SOURCES["S1"]}, reply,
                             reserve={"S2":("controls", SOURCES["S2"]), "S3":("unused","never transmitted")})
    first = result["initial"]["graph"]
    assert first["classification"] == "unresolved" and first["target"] is None
    assert "S2" not in first["nodes"]
    assert "S3" not in result["graph"]["nodes"]
    assert target(result["graph"])["cited_sources"] == ["S2"]


def test_recall_flags_changed_conclusion_and_retains_failed_alternatives(tmp_path, monkeypatch):
    monkeypatch.setenv(inv.provenance.STATE_ENV, str(tmp_path))
    args = (tmp_path, "Question", SOURCES, {})
    memory(*args, save=run())
    assert not memory(*args)["different_targets"]
    memory(*args, save=run(changes={"synthesis":{"answer":"B"}}))
    recalled = memory(*args)
    assert recalled["different_targets"] and recalled["review_needed"]
    assert [target(r["graph"])["text"] for r in recalled["records"]] == ["A","B"]


def test_recomputed_minority_claim_is_retained_even_when_final_answer_is_wrong():
    source = "A: 12 withdrawals among 120. B: 8 withdrawals among 40."
    result = inv.investigate("Which group had a higher rate?", {"S1":source},
                             lambda role, *_: (report("S1",source,answer="B" if role == "claude" else "A"), {}))
    g = result["graph"]
    assert target(g)["classification"] == "calculation_contradicted"
    assert any(n.get("classification") == "calculation_verified" and n["text"] == "B" for n in g["nodes"].values())
    assert result["answer"] is None
