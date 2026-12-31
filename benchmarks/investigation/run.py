"""Matched, fully offline investigation gate controls (#170). No live mode."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import subprocess

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import investigate as inv

ARMS = ("existing", "discovery", "challenge", "laboratory")
MARKER = "PRIVATE_SCORING_ONLY_8C9F"
PLAN_MARKER = "PRIVATE_OPERATOR_PLAN_71D0"


def load(name):
    return json.loads((HERE / name).read_text())


def exercise(case, arm):
    """The scripted backend receives no scoring key or lab plan; first pass is source-only."""
    prompts = []
    responses = case["script"]

    def callback(role, system, prompt):
        packet, _ = json.JSONDecoder().raw_decode(prompt)
        challenge = "Scientific challenge" in system
        synthesis = "Adjudicate" in system
        stage = "challenge" if challenge else "synthesis" if synthesis else role
        sid = sorted(packet["sources"])[0]
        text = packet["sources"][sid]
        prompts.append(dict(stage=stage, role=role, system=system, prompt=prompt))
        if challenge:
            return dict(source=sid, quote=text, **responses["challenge"]), {}
        return dict(answer=responses.get(stage, responses["default"]), source=sid, quote=text,
                    occurrences="1", objection="Scripted alternative; inspect the approved records.",
                    test="Compare the registered observation.", status="supported", request="none"), {}

    options = dict(discovery=arm != "existing", red_team=arm in ("challenge", "laboratory"))
    if arm == "laboratory":
        options.update(lab=case["plan"], lab_budget=case.get("budget", 6))
    result = inv.investigate(case["question"], case["sources"], callback, **options)
    # Compare only the actual independent first-pass dispatches; later stages may
    # intentionally receive anonymous reports and challenge targets.
    independent = [p for p in prompts if p["stage"] not in ("synthesis", "challenge")]
    leaked = sum(any(marker in p["prompt"] or marker in p["system"]
                     for marker in (MARKER, PLAN_MARKER)) for p in prompts)
    packet_violations = sum(json.loads(p["prompt"]) != dict(question=case["question"], sources=case["sources"],
                            available={}) for p in independent)
    complete_blind = len(independent) == 3 and {p["role"] for p in independent} == {"codex", "claude", "gemini"}
    fingerprints = {p["role"]: hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest()
                    for p in independent}
    return dict(status=result["status"], answer=result["answer"], calls=len(prompts),
                leakage=leaked, packet_violations=packet_violations, complete_blind=complete_blind, independent=fingerprints,
                challenge=result.get("challenge", {}).get("resolution"),
                laboratory=result.get("lab"))


def run(cases, reverse=False):
    """Rotate order without reusing callbacks or report objects between arms."""
    rows = []
    for i, case in enumerate(cases):
        rotation = i % len(ARMS)
        order = ARMS[rotation:] + ARMS[:rotation]
        if reverse:
            order = order[::-1]
        arms = {arm: exercise(case, arm) for arm in order}
        blind = [arms[arm]["independent"] for arm in ARMS[1:]]
        rows.append(dict(id=case["id"], domain=case["domain"], order=order, arms=arms,
                         same_blind_dispatch=(all(arms[arm]["complete_blind"] for arm in ARMS[1:])
                                              and all(b == blind[0] for b in blind))))
    return rows


def disposition(result, expected):
    if (result["status"] == "proposed") != (result["answer"] is not None):
        raise ValueError("Invalid proposal/answer invariant")
    if result["status"] == "blocked":
        return "blocked"
    if result["answer"] is None:
        return "appropriate_abstention" if expected is None else "unanswered"
    return "correct" if result["answer"] == expected else "incorrect"


def score(rows, key):
    if set(key) != {row["id"] for row in rows}:
        raise ValueError("Scoring key and case IDs do not match")
    acceptable = {"correct", "appropriate_abstention"}
    summary = {}
    for arm in ARMS:
        counts = dict(correct=0, incorrect=0, appropriate_abstention=0, unanswered=0, blocked=0,
                      gains=0, losses=0, false_challenges_raised=0, false_challenges_unresolved=0,
                      missed_material_errors=0, scripted_calls=0, deterministic_checks=0, leakage=0, packet_violations=0)
        for row in rows:
            expected = key[row["id"]]
            result = row["arms"][arm]
            outcome = disposition(result, expected["answer"])
            baseline = disposition(row["arms"]["existing"], expected["answer"])
            counts[outcome] += 1
            counts["gains"] += outcome in acceptable and baseline not in acceptable
            counts["losses"] += baseline in acceptable and outcome not in acceptable
            counts["false_challenges_raised"] += (expected["challenge"] == "false" and result["challenge"] is not None)
            counts["false_challenges_unresolved"] += (expected["challenge"] == "false" and result["challenge"] == "unresolved")
            counts["missed_material_errors"] += (expected["challenge"] == "material" and outcome == "incorrect")
            counts["scripted_calls"] += result["calls"]
            counts["deterministic_checks"] += len((result["laboratory"] or {}).get("executed", []))
            counts["leakage"] += result["leakage"]
            counts["packet_violations"] += result["packet_violations"]
        summary[arm] = counts
    return summary


def provenance():
    paths = [HERE / name for name in ("run.py", "cases.json", "key.json")]
    paths += [ROOT / "tools" / name for name in ("investigate.py", "claim_checks.py",
              "scientific_challenge.py", "scientific_evidence.py", "scientific_lab.py", "investigation_recovery.py")]
    return dict(revision=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reverse", action="store_true")
    args = parser.parse_args()
    rows = run(load("cases.json"), args.reverse)
    # Load reference decisions only after all dispatches return.
    key = load("key.json")
    print(json.dumps(dict(mode="offline_scripted_controls", provenance=provenance(),
                          summary=score(rows, key), rows=rows,
                          limitations="Gate mechanics only; scripted outcomes do not estimate model accuracy."), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
