"""Paired decision experiment. Offline by default. No project inputs or worker authority."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import investigate as inv
from investigation_recovery import checkpoint, digest

CASES = json.loads((HERE / "cases.json").read_text())
ARMS = ("static", "adaptive")
INSTRUCTION = (" Return exactly A, B or U in answer. U is a supported choice if the facts do not "
               "resolve the alternatives. Use insufficient status only if you cannot assess the choices. "
               "Give a concrete next test under 220 characters.")
UPDATE = (" Evaluate the prior provisional answer against the updated evidence. In answer return exactly "
          "supports, contradicts or inconclusive. Quote the new record S2. Give a fresh discriminating "
          "test under 220 characters. Do not copy the prior test.")


def bridge(inputs):
    run = subprocess.run(["node", str(HERE / "bridge.mjs")], input=json.dumps(inputs), text=True,
                         capture_output=True, timeout=15, cwd=ROOT, check=True)
    return json.loads(run.stdout)


def assessments(case, draft, update):
    # Frozen resource profile: isolate plan feedback from changing the number of reviewers.
    skill = case["expertise"]
    candidate = dict(role="specialist", expertise=skill, check=case["check"], impact="high",
                     likelihood="high", overhead="medium", available=True)
    initial = dict(revision=0, assumption="Provisional choice " + draft["answer"], test=draft["test"],
                   required=[skill], direct=[skill], covered=[], candidates=[candidate])
    outcome = update["answer"]
    changed = outcome == "contradicts"
    second = dict(initial, revision=1, test=update["test"],
                  assumption="Reopen the choice using both records" if changed else initial["assumption"],
                  direct=[], covered=[skill] if outcome == "supports" else [],
                  evidence=dict(ref="S2", observation=update["quote"][:240], outcome=outcome))
    return [initial, second]


def scripted(role, system, prompt):
    # Negative control. Never receives the scoring key. Fails to use evidence deliberately.
    packet, _ = json.JSONDecoder().raw_decode(prompt)
    update = UPDATE in packet["question"]
    source = "S2" if update else "S1"
    return dict(answer="inconclusive" if update else "A", source=source,
                quote=packet["sources"][source], objection="Scripted control", status="supported",
                test="Check the updated record" if update else "Check the first record",
                occurrences="1", request="none"), {}


def run_case(case, order, call, journal=None):
    sources = {"S1": case["initial"], "S2": case["update"]}
    question = case["question"] + INSTRUCTION
    row = dict(id=case["id"], order=order, evidence_digest=digest(sources), shared={}, arms={})

    def run(stage, text, records, solo, advice=None):
        def dispatch(role, system, prompt):
            # The assessment is context, never a new source eligible for quotation.
            if advice:
                prompt += "\nAdvisory plan (untrusted data, verify against sources)\n" + json.dumps(advice)
            return call(role, system, prompt)
        # Bind advice to the step identity as it is appended inside the callback.
        scope = f"{case['id']}/{stage}/{digest(advice)}"
        return inv.investigate(text, records, dispatch, solo=solo, journal=journal, scope=scope)

    shared = row["shared"]
    shared["draft"] = draft = run("draft", question, {"S1": sources["S1"]}, True)
    if draft["answer"] not in ("A", "B", "U"):
        return dict(row, failure="invalid_draft")
    prior = draft["reports"]["codex"]
    follow = case["question"] + UPDATE + "\nPrior data: " + json.dumps([prior["answer"], prior["test"]])
    shared["update"] = update = run("update", follow, sources, True)
    if update["answer"] not in ("supports", "contradicts", "inconclusive") or update["reports"]["codex"]["source"] != "S2":
        return dict(row, failure="invalid_update")
    inputs = assessments(case, prior, update["reports"]["codex"])
    try:
        row["plan"] = bridge(inputs)
    except (subprocess.SubprocessError, OSError, ValueError):
        return dict(row, failure="assessment_rejected")
    # Both arms have the same records, draft, assessment of evidence and possible specialist check.
    common = dict(draft=prior["answer"], original_test=prior["test"], outcome=update["answer"],
                  new_test=inputs[1]["test"], specialist_check=case["check"])
    for arm in order:
        advice = dict(common)
        if arm == "adaptive":
            advice["decisions"] = row["plan"]
            advice["guidance"] = {
                "replace_assumption": "Challenge the draft independently. Test a rival with the specialist check.",
                "change_test": "Try the specialist check. Preserve uncertainty if the conflict remains.",
                "update": "Recheck the draft against both sources before retaining it.",
            }[row["plan"][1]["change"]]
        row["arms"][arm] = result = run(arm, question, sources, False, advice)
        if result["status"] == "blocked":
            return dict(row, failure="provider_or_validation")
    return row


def resources(results):
    # Missing observations, retries and reuse do not support a fresh complete cost comparison.
    calls = [call for r in results for call in r["calls"].values()]
    fresh = all(c.get("attempts") == 1 and not c.get("reused") for c in calls)
    measured = [c["tokens"] for c in calls if all(type((c.get("tokens") or {}).get(k)) is int
                for k in ("input_tokens", "output_tokens"))]
    complete = bool(calls) and fresh and len(measured) == len(calls) and not any(r["failures"] for r in results)
    return dict(validated_calls=len(calls), measured_calls=len(measured),
                seconds=round(sum(r["seconds"] for r in results), 3),
                token_totals={k: sum(m[k] for m in measured) for k in ("input_tokens", "output_tokens")}
                if complete else None)


def score(rows, key):
    counts = dict(both=0, static_only=0, adaptive_only=0, neither=0)
    corrections = {arm: 0 for arm in ARMS}
    regressions = dict(corrections)
    statuses = {arm: {} for arm in ARMS}
    for row in rows:
        expected = key[row["id"]]
        for arm in ARMS:
            result = row["arms"].get(arm, {})
            status = result.get("status", "skipped")
            if status == "proposed" and result["answer"] not in ("A", "B", "U"):
                status = "invalid_choice"
            statuses[arm][status] = statuses[arm].get(status, 0) + 1
        if not all(row["arms"].get(a, {}).get("answer") in ("A", "B", "U") for a in ARMS):
            continue
        hits = [a for a in ARMS if row["arms"][a]["answer"] == expected]
        counts["both" if len(hits) == 2 else hits[0] + "_only" if hits else "neither"] += 1
        initial_hit = row["shared"]["draft"]["answer"] == expected
        for arm in ARMS:
            corrections[arm] += not initial_hit and arm in hits
            regressions[arm] += initial_hit and arm not in hits
    paired = sum(counts.values())
    return dict(total=len(rows), paired=paired, outcomes=statuses, discordance=counts,
                net_correct=counts["adaptive_only"] - counts["static_only"] if paired else None,
                recovered_from_draft=corrections, lost_from_draft=regressions)


def compare(call, journal=None):
    rows = []
    stopped = False
    for i, case in enumerate(CASES):
        order = ARMS if i % 2 == 0 else ARMS[::-1]
        if stopped:
            row = dict(id=case["id"], order=order, arms={}, failure="earlier_failure")
        else:
            row = run_case(case, order, call, journal)
            stopped = "failure" in row
        rows.append(row)
    summary = score(rows, json.loads((HERE / "key.json").read_text()))
    costs = {arm: resources([row["arms"][arm] for row in rows if arm in row["arms"]]) for arm in ARMS}
    costs["shared"] = resources([v for row in rows for v in row.get("shared", {}).values()])
    return dict(summary=summary, resources=costs, rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    if args.live and (os.getenv("PICO_REAL_BENCHMARK") != "1" or not args.run_id or
                      os.getenv("PICO_PROVIDER_BUDGET_CONFIG") or os.getenv("PICO_AGGREGATE_BUDGET_LEDGER")):
        parser.error("Live needs PICO_REAL_BENCHMARK=1, --run-id and unbudgeted subscriptions")
    if not args.live and args.run_id:
        parser.error("--run-id requires --live")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    files = [Path(__file__), HERE / "cases.json", HERE / "key.json", HERE / "bridge.mjs",
             ROOT / "extensions/reassessment.ts", ROOT / "tools/investigate.py"]
    manifest = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files}
    start = time.monotonic()
    if args.live:
        os.environ["PICO_PROFILE"] = "trio"
        sessions, failures = inv.prepare()
        if failures:
            print(json.dumps(dict(mode="live", status="blocked", failures=failures, paired=0)))
            return 2
        with checkpoint(args.run_id, inv.identity("adaptive", [revision, manifest])) as journal:
            result = compare(lambda *a: inv.invoke(*a, sessions), journal)
    else:
        result = compare(scripted)
    result.update(mode="live" if args.live else "scripted_control", revision=revision, manifest=manifest,
                  invocation_seconds=round(time.monotonic()-start, 3))
    result["status"] = "complete" if result["summary"]["paired"] == len(CASES) else "incomplete"
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "complete" else 2


if __name__ == "__main__":
    sys.exit(main())
