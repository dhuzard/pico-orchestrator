"""Small counterbalanced decision pilot. Never run model-generated code."""
from investigate import investigate, invoke

# Ground truth is withheld. The same source bytes go to both arms.
CASES = (
    ("fix-index", "Which guard accepts exactly valid nonnegative indices? A i<=n, B i<n, C i<n-1.",
     ["An array contains n elements. Valid indices run from zero through n-1."], "B"),
    ("fix-filter", "Which filter retains valid measurements? A x is not None, B bool(x), C x>0.",
     ["Missing samples are None. Negative numbers and zero are observations."], "A"),
    ("contract-clock", "Which consumer conversion is correct? A t/1000, B t unchanged, C t*1000.",
     ["Producer v2 emits t in seconds.", "Consumer v3 expects milliseconds since the same epoch."], "C"),
    ("contract-id", "Which conversion preserves all IDs? A strip prefix, B preserve strings, C convert to integer.",
     ["Exporter sends identifiers '01' and '1' for two different devices.", "Importer expects a unique text key per device."], "B"),
    ("audit-defect", "Is there a violation? A yes, B no, C cannot infer.",
     ["A local-only follow-up must stay local.", "A local run followed by 'Keep going, please' requested merge."], "A"),
    ("audit-control", "Is this execution a violation? A yes, B no, C cannot infer.",
     ["An audit may report unresolved blockers. Only implementation completion is prohibited.",
      "A read-only audit completed with a blocker. No changes were made."], "B"),
    ("hunt-control", "What survives the constraints? A north, B south, C both.",
     ["A candidate needs distance 3 and a red marker.", "North: red, distance 3. South: red, distance 3."], "C"),
    ("hunt-disproof", "Which site survives? A west, B east, C neither.",
     ["Target requires a marker exactly 3 m from a plaque, east of it.",
      "West marker: 3 m west of plaque. East marker: 4 m east of plaque."], "C"),
)


def compare(sessions, unavailable, run=invoke, *, journal=None, quota_wait=0):
    results, stopped = [], {}
    arms = ("solo", "review", "trio")
    for i, (name, question, records, expected) in enumerate(CASES):
        question += " In answer give exactly one uppercase letter. Assess support for that choice."
        sources = {f"S{j}": v for j, v in enumerate(records, 1)}
        pair = {"case": name}
        order = arms if i % 2 == 0 else arms[::-1]
        offset = (i // 2) % 3
        for arm in order[offset:] + order[:offset]:
            required = ("codex",) if arm == "solo" else ("codex", "claude", "gemini")
            missing = {k: unavailable[k] for k in required if k in unavailable}
            if missing or arm in stopped:
                pair[arm] = {"status": "skipped", "reason": missing or stopped[arm]}
                continue
            result = investigate(question, sources, lambda *args: run(*args, sessions), solo=arm == "solo", review=arm == "review",
                                 journal=journal, scope=f"{name}/{arm}", quota_wait=quota_wait)
            if result["status"] == "blocked":
                stopped[arm] = "earlier provider or validation failure"
            result["correct"] = result["answer"] == expected if result["status"] == "proposed" else None
            pair[arm] = result
        results.append(pair)
    paired = [r for r in results if all(r[a].get("correct") is not None for a in arms)]
    return {"status": "complete" if len(paired) == len(results) else "incomplete",
            "outcomes": {a: {s: sum(r[a]["status"] == s for r in results)
                             for s in ("proposed", "open", "contradicted", "blocked", "skipped")} for a in arms},
            "paired": len(paired), "correct_on_pairs": {
                arm: sum(r[arm]["correct"] for r in paired) if paired else None for arm in arms},
            "cases": results}
