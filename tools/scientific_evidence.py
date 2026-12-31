"""Deterministic evidence accounting for validated investigation reports."""
import hashlib
import re

import claim_checks
from investigation_recovery import digest


def origins_for(manifest, pairs):
    origins = {}
    for sid, name in pairs:
        if sid not in manifest or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", name):
            raise ValueError("Expected a manifest ID and a short origin label")
        origins.setdefault(sid, set()).add(name)
    return {sid: sorted(names) for sid, names in origins.items()}


def families(sources, origins, reports):
    """Collapse overlapping lineage transitively. Matching quotations are a conservative proxy."""
    groups = {sid: {sid} for sid in sources}
    seen, links = {}, []

    def link(sid, token):
        other = seen.setdefault(token, sid)
        if other in groups[sid]:
            return
        links.append(dict(start=sid, relation="shared_" + token[0], end=other))
        merged = groups[sid] | groups[other]
        for member in merged:
            groups[member] = merged

    for sid, text in sources.items():
        link(sid, ("content", " ".join(text.split())))
        for name in origins.get(sid, []):
            link(sid, ("origin", name))
    for report in reports:
        # Even when two analysts selected different spans, a cited excerpt
        # duplicated in another source cannot corroborate itself.
        excerpt = " ".join(report["quote"].split())
        for sid, text in sources.items():
            if excerpt in " ".join(text.split()):
                link(sid, ("excerpt", excerpt))
    return {sid: min(group) for sid, group in groups.items()}, links


def build(question, sources, result, origins=None, *, solo=False):
    """Edges point from a report or check to its inputs and its target claim."""
    origins = origins or {}
    nodes = {}

    def node(key, kind, **data):
        nodes[key] = dict(kind=kind, **data)
        return key

    def edge(start, relation, end):
        edges.append(dict(start=start, relation=relation, end=end))

    reports = result["reports"]
    groups, edges = families(sources, origins, (reports[r] for r in sorted(reports) if r != "synthesis"))
    for sid, text in sources.items():
        node(sid, "source", sha256=hashlib.sha256(text.encode()).hexdigest(),
             origins=origins.get(sid, []), family=groups[sid])
    claims = {}
    for role, report in sorted(reports.items()):
        answer = report["answer"]
        cid = "claim-" + digest([question, answer])
        claims.setdefault(cid, set())
        node(cid, "claim", text=answer)
        sid = report["source"]
        quote = report["quote"]
        ledger = result["ledger"][role]
        rid = node("report-" + role, "report", role=role, assessment=report["status"])
        span = node("span-" + role, "excerpt", offset=sources[sid].index(quote),
                    length=len(quote), sha256=hashlib.sha256(quote.encode()).hexdigest(),
                    occurrence_check=ledger["verification"], predicted=ledger["predicted"],
                    observed=ledger["observed"])
        edge(rid, "cites", span)
        edge(span, "from", sid)
        edge(rid, "proposes" if report["status"] == "supported" else "withholds", cid)
        objection = node("objection-" + role, "objection", text=report["objection"])
        test = node("test-" + role, "proposed_test", text=report["test"])
        edge(rid, "raises", objection)
        edge(objection, "challenges", cid)
        edge(rid, "suggests", test)
        if role != "synthesis" and report["status"] == "supported" and ledger["verification"] == "verified":
            claims[cid].add(sid)

    for cid, cited in claims.items():
        count = len({groups[sid] for sid in cited})
        # Distinct filenames or unique strings never establish independence.
        lineage = ("none" if not count else "one_family" if count == 1 else
                   "distinct_declared" if all(origins.get(s) for s in cited) else "unknown")
        check_status = claim_checks.verify(question, sources, nodes[cid]["text"])["status"]
        classification = ("calculation_" + check_status if check_status in ("verified", "contradicted") else
                          "unresolved" if check_status == "unresolved" else
                          "reported" if cited else "unsubstantiated")
        nodes[cid].update(cited_sources=sorted(cited), families=count, lineage=lineage,
                          classification=classification)

    final = "synthesis" if "synthesis" in reports else "codex" if solo and "codex" in reports else None
    target = "claim-" + digest([question, reports[final]["answer"]]) if final else None
    if final == "synthesis":
        for role in sorted(reports.keys() - {"synthesis"}):
            edge("report-synthesis", "considers", "report-" + role)
    check = result["claim_check"]
    if target and check["status"] != "unchecked":
        node("calculation", "calculation", **check)
        edge("calculation", check["status"], target)
        for sid in sorted({item["source"] for item in check.get("trace", [])}):
            edge("calculation", "uses", sid)
    if result["status"] == "blocked":
        classification = "blocked"
    elif result["status"] == "contradicted":
        classification = "calculation_contradicted" if check["status"] == "contradicted" else "citation_failed"
    elif result["status"] == "open":
        classification = "unresolved"
    elif check["status"] == "verified":
        classification = "calculation_verified"
    elif result["differing_answers"]:
        classification = "divergent_answers"
    elif target and nodes[target]["lineage"] == "distinct_declared":
        classification = "multiple_declared_origins"
    else:
        classification = "provisional"
    return dict(version=1, question_id=digest(question), packet=result["packet"], nodes=nodes,
                edges=edges, target=target, classification=classification,
                dissent=sorted(result["differing_answers"]))
