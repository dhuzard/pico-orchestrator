"""Bounded, operator-approved hypothesis checks. No generated code or providers."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import stat

import claim_checks
from investigation_recovery import digest

VERSION = 1
MAX_TESTS = 8
MAX_HYPOTHESES = 8
MAX_BUDGET = 6
LEVELS = ("low", "medium", "high")
ID = re.compile(r"[a-z][a-z0-9_-]{0,47}")
LABEL = re.compile(r"[a-z][\w-]{0,40}", re.ASCII)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read_plan(path):
    """An explicit local operator input, not a source or a provider instruction."""
    path = Path(path)
    if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_size > 65536:
        raise ValueError("Expected an ordinary laboratory JSON plan up to 64 KiB")

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate laboratory JSON key")
            value[key] = item
        return value

    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Laboratory plan exceeds 64 KiB")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def validate(plan, ids, budget, check_text):
    """Copy and validate the complete proposed plan before any observation."""
    if type(budget) is not int or not 0 <= budget <= MAX_BUDGET:
        raise ValueError("Laboratory budget must be 0 to 6 checks")
    if (not isinstance(plan, dict) or set(plan) != {"version", "baseline", "hypotheses", "tests"}
            or type(plan["version"]) is not int or plan["version"] != VERSION):
        raise ValueError("Expected a version 1 laboratory plan")
    candidates, tests = plan["hypotheses"], plan["tests"]
    if (not isinstance(candidates, list) or not 2 <= len(candidates) <= MAX_HYPOTHESES
            or not isinstance(tests, list) or not 1 <= len(tests) <= MAX_TESTS):
        raise ValueError("Expected 2 to 8 hypotheses and 1 to 8 proposed checks")

    def valid_id(value):
        return isinstance(value, str) and ID.fullmatch(value)

    def checked_text(value):
        if not isinstance(value, str) or not 1 <= len(value) <= 1600:
            raise ValueError("Invalid laboratory text")
        check_text(value)

    hypotheses = set()
    for row in candidates:
        if (not isinstance(row, dict) or set(row) != {"id", "description", "answer"}
                or not valid_id(row["id"]) or row["id"] in hypotheses):
            raise ValueError("Expected distinct laboratory hypothesis IDs")
        checked_text(row["answer"])
        checked_text(row["description"])
        # Distinct mechanisms can predict the same answer to the question.
        # Their identities must still remain separate in the survivor set.
        hypotheses.add(row["id"])
    if not valid_id(plan["baseline"]) or plan["baseline"] not in hypotheses:
        raise ValueError("Expected an explicit baseline hypothesis ID")
    seen = set()
    for test in tests:
        if not isinstance(test, dict):
            raise ValueError("Invalid laboratory test")
        operation = test.get("operation")
        fields = {"id", "effort", "operation", "sources", "predictions"}
        if operation == "count":
            fields.add("quote")
        if (set(test) != fields or operation not in ("count", "compare")
                or not valid_id(test["id"]) or test["id"] in seen or test["effort"] not in LEVELS):
            raise ValueError("Expected a distinct approved deterministic laboratory test")
        used = test["sources"]
        if (not isinstance(used, list) or not used or any(not isinstance(s, str) or s not in ids for s in used)
                or len(set(used)) != len(used) or (operation == "count" and len(used) != 1)):
            raise ValueError("Expected distinct approved source IDs for laboratory test")
        predictions = test["predictions"]
        if not isinstance(predictions, dict) or set(predictions) != hypotheses:
            raise ValueError("Each test needs exactly one prediction per hypothesis")
        if operation == "count":
            checked_text(test["quote"])
            if any(type(p) is not int or not 0 <= p <= 24000 for p in predictions.values()):
                raise ValueError("Count predictions must be integers from 0 to 24000")
        elif any(not isinstance(p, str) or not LABEL.fullmatch(p) for p in predictions.values()):
            raise ValueError("Comparison predictions must be lowercase labels or tie")
        seen.add(test["id"])
    return deepcopy(plan)


def precommit(plan, budget, question, sources, reserve, check_text, journal=None, scope="run"):
    """Freeze baseline, rivals, predictions and source versions before provider calls."""
    approved = {**sources, **{sid: pair[1] for sid, pair in reserve.items()}}
    plan = validate(plan, approved, budget, check_text)
    binding = {sid: dict(sha256=_sha(text), reserve=sid in reserve) for sid, text in sorted(approved.items())}
    committed = dict(version=VERSION, source_digest=digest([question, binding]), question_sha256=_sha(question),
                     sources=binding, budget=budget, plan=plan)
    checksum = digest(committed)
    record = dict(precommit=committed, precommit_sha256=checksum)
    if journal:
        step = f"{scope}/lab/plan"
        steps = journal.state["steps"]
        if step in steps:
            if digest(steps[step]) != digest(record):
                raise ValueError("Laboratory precommit changed; use a new run ID")
        elif any(key.startswith(f"{scope}/") for key in steps):
            raise ValueError("Laboratory precommit missing before prior checkpoint steps")
        else:
            journal.save(step, deepcopy(record))
    return record


def pending(commitment, stop):
    """Preview/preflight result, with no executed checks or claim consistency."""
    committed = commitment["precommit"]
    plan, budget = committed["plan"], committed["budget"]
    return dict(deepcopy(commitment), proposed=deepcopy(plan["tests"]), executed=[],
                survivors=sorted(h["id"] for h in plan["hypotheses"]), failed=[], stop=stop,
                stop_test=None, budget=budget, remaining=budget)


def _choose(tests, survivors):
    """Same categorical minimax, effort and ID ordering as Reassessment.choose."""
    ranked = []
    for test in tests:
        worst = max(Counter(test["predictions"][hid] for hid in survivors).values())
        if worst < len(survivors):
            ranked.append((worst, LEVELS.index(test["effort"]), test["id"], test))
    return min(ranked)[-1] if ranked else None


def _evidence(test, families, question):
    # Conservative repeat detection: same operation on a known dependent
    # source family is not fresh corroboration. Keep raw source hashes and
    # exact operands separately for replay.
    inputs = sorted({families[sid] for sid in test["sources"]})
    operand = test["quote"] if test["operation"] == "count" else question
    return digest([test["operation"], inputs, " ".join(operand.split())])


def _execute(test, survivors, sources, question, families, evidence_id):
    selected = {sid: sources[sid] for sid in sorted(test["sources"])}
    trace = None
    if test["operation"] == "count":
        outcome = next(iter(selected.values())).count(test["quote"])
    else:
        # Only the existing closed comparison grammar is allowed; unsupported
        # questions or ambiguous data yield no observation, never a guess.
        check = claim_checks.verify(question, selected, "__laboratory__")
        outcome = check.get("expected")
        trace = {k: v for k, v in check.items() if k != "status"}
    remaining = [hid for hid in survivors if outcome is None or test["predictions"][hid] == outcome]
    return dict(id=test["id"], operation=test["operation"], status="inconclusive" if outcome is None else "observed",
                outcome=outcome, evidence=evidence_id, source_hashes={sid: _sha(text) for sid, text in selected.items()},
                families={sid: families[sid] for sid in selected}, trace=trace, survivors=remaining,
                failed=[hid for hid in survivors if hid not in remaining])


def run(question, sources, result, commitment, journal=None, scope="run"):
    """Deterministically replay or extend the plan on released, unchanged evidence."""
    committed = commitment["precommit"]
    checksum = commitment["precommit_sha256"]
    if checksum != digest(committed) or _sha(question) != committed["question_sha256"]:
        raise ValueError("Invalid laboratory source binding")
    graph = result["graph"]
    families = {sid: node["family"] for sid, node in graph["nodes"].items() if node["kind"] == "source"}
    if set(sources) != set(families) or any(_sha(text) != committed["sources"].get(sid, {}).get("sha256")
                                           for sid, text in sources.items()):
        raise ValueError("Laboratory source versions changed")
    plan, budget = committed["plan"], committed["budget"]
    survivors = sorted(row["id"] for row in plan["hypotheses"])
    executed, failed, seen = [], [], set()
    stop, stop_test = None, None
    step = f"{scope}/lab/progress"
    basis = digest([checksum, result["packet"], result["status"], result["reports"], result.get("challenge"), families])
    stored = journal.state["steps"].get(step) if journal else None
    if stored is not None and (not isinstance(stored, dict) or set(stored) != {"basis", "executed", "stop", "stop_test"}
                               or stored["basis"] != basis or not isinstance(stored["executed"], list)
                               or len(stored["executed"]) > budget
                               or (stored["stop"] is None and stored["stop_test"] is not None)):
        raise ValueError("Laboratory checkpoint does not match these inputs")
    previous = stored["executed"] if stored else []

    def state():
        return dict(basis=basis, executed=executed, stop=stop, stop_test=stop_test)

    # Pure checks may be recomputed after an interruption; replay does not add
    # slots to the budget. Every persisted observation must match that replay.
    while True:
        if result["status"] == "blocked":
            stop = "upstream_blocked"
        elif not survivors:
            stop = "none_fit"
        elif len(survivors) == 1:
            stop = "one_consistent"
        elif len(executed) >= budget:
            stop = "budget"
        else:
            completed = {row["id"] for row in executed}
            eligible = [t for t in plan["tests"] if t["id"] not in completed and set(t["sources"]) <= sources.keys()]
            test = _choose(eligible, survivors)
            if test is None:
                stop = "no_useful_test"
            else:
                evidence_id = _evidence(test, families, question)
                if evidence_id in seen:
                    stop, stop_test = "repeated_evidence", test["id"]
        if stop:
            break
        if len(executed) >= len(previous) and stored and stored["stop"] is not None:
            raise ValueError("Laboratory checkpoint stopped before deterministic replay")
        row = _execute(test, survivors, sources, question, families, evidence_id)
        replaying = len(executed) < len(previous)
        if replaying and digest(previous[len(executed)]) != digest(row):
            raise ValueError("Laboratory observation changed in checkpoint")
        executed.append(row)
        survivors = row["survivors"]
        failed.extend(row["failed"])
        seen.add(evidence_id)
        if journal and not replaying:
            journal.save(step, deepcopy(state()))
    if len(executed) < len(previous) or (stored and stored["stop"] is not None and digest(stored) != digest(state())):
        raise ValueError("Laboratory checkpoint does not match deterministic stopping state")
    if journal and stop != "upstream_blocked":
        journal.save(step, deepcopy(state()))
    output = pending(commitment, stop)
    output.update(executed=executed, survivors=survivors, failed=sorted(failed),
                  stop_test=stop_test, remaining=budget-len(executed))
    # Laboratory consistency is not scientific proof and cannot restore a
    # proposal withheld by citation, synthesis, arithmetic, or challenge.
    if result["status"] == "proposed":
        matching = [h for h in plan["hypotheses"] if h["id"] in survivors and h["answer"] == result["answer"]]
        if stop != "one_consistent" or not matching:
            result.update(status="open", answer=None)
            graph.update(lab_prior_classification=graph["classification"], classification="unresolved")
    result["lab"] = output
    _attach_graph(graph, plan, executed, failed, checksum)


def _attach_graph(graph, plan, executed, failed, checksum):
    nodes, edges = graph["nodes"], graph["edges"]
    for row in plan["hypotheses"]:
        hid = row["id"]
        nodes["hypothesis-" + hid] = dict(kind="hypothesis", answer=row["answer"], description=row["description"],
                                          baseline=hid == plan["baseline"], status="eliminated" if hid in failed else
                                          "not_eliminated" if any(r["status"] == "observed" for r in executed) else "untested")
        for cid, node in graph["nodes"].items():
            if node["kind"] == "claim" and node["text"] == row["answer"]:
                edges.append(dict(start="hypothesis-" + hid, relation="corresponds_to", end=cid))
    for test in plan["tests"]:
        tid = "lab-test-" + test["id"]
        nodes[tid] = dict(kind="proposed_lab_test", operation=test["operation"], effort=test["effort"],
                          predictions=test["predictions"], source_ids=test["sources"], precommit_sha256=checksum)
        if test["operation"] == "count":
            nodes[tid]["quote_sha256"] = _sha(test["quote"])
        for sid in test["sources"]:
            if sid in nodes:
                edges.append(dict(start=tid, relation="proposes_using", end=sid))
    for row in executed:
        eid, tid = "lab-execution-" + row["id"], "lab-test-" + row["id"]
        nodes[eid] = dict(kind="lab_execution", **row)
        edges.append(dict(start=eid, relation="executes", end=tid))
        for sid in row["source_hashes"]:
            edges.append(dict(start=eid, relation="uses", end=sid))
        for hid in row["failed"]:
            edges.append(dict(start=eid, relation="eliminates", end="hypothesis-" + hid))
