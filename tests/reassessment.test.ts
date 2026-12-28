import { test } from "node:test";
import assert from "node:assert/strict";
import { Value } from "typebox/value";
import { Assessment, Reassessment } from "../extensions/reassessment.ts";

const role = (role: string, expertise: string) => ({
  role, expertise, check: "Inspect " + role, impact: "high" as const, likelihood: "high" as const,
  overhead: "low" as const, available: true,
});
const initial = {
  revision: 0, assumption: "Loss to follow-up is balanced", test: "Compare missing outcomes by arm",
  required: ["design", "statistics", "privacy", "counts"], covered: ["design"], direct: ["counts"],
  candidates: [role("methods", "design"), role("analyst", "statistics"), role("counter", "counts"),
    { ...role("external", "privacy"), available: false },
    { ...role("second", "statistics"), overhead: "medium" as const },
    { ...role("expensive", "statistics"), overhead: "high" as const },
    { ...role("unlikely", "privacy"), likelihood: "low" as const }],
};
const revision = {
  ...initial, revision: 1, assumption: "Attrition may bias the effect", test: "Sensitivity analysis under differential attrition",
  covered: ["design", "counts"], direct: [],
  evidence: { ref: "table-1", observation: "12 versus 2 withdrawals in equal arms", outcome: "contradicts" as const },
};

test("triage prefers direct checks, discounts redundant workers and flags unavailable expertise", () => {
  const plan = new Reassessment();
  assert.ok(Value.Check(Assessment, initial));
  const result = plan.assess(initial);
  assert.ok(result.ok);
  assert.equal(result.next, "check_direct");
  assert.deepEqual(result.unresolved, ["privacy"]);
  assert.deepEqual(Object.fromEntries(result.options.map(c => [c.role,c.reason])), {
    methods:"no_gap", analyst:"consider", counter:"direct_check", external:"unavailable",
    second:"overlap", expensive:"overhead", unlikely:"overhead",
  });
  const changed = plan.assess(revision);
  assert.ok(changed.ok);
  assert.equal(changed.next, "evaluate_with_route_task");
  assert.deepEqual(changed.now_covered, ["counts"]);
  assert.equal(changed.change, "replace_assumption");
});

test("contradictions retire assumptions, stale updates and repeated observations do not advance state", () => {
  const plan = new Reassessment();
  plan.assess(initial);
  plan.flagReview();
  assert.equal(plan.assess(initial).ok, false);
  assert.equal(plan.assess({...revision, test:initial.test}).ok, false);
  assert.equal(plan.assess({...revision, assumption:initial.assumption}).ok, false);
  assert.equal(plan.summary()?.review_pending, true);
  assert.ok(plan.assess(revision).ok);
  assert.equal(plan.summary()?.review_pending, false);
  const updated = {...revision, revision:2, evidence:{...revision.evidence, outcome:"supports" as const}};
  assert.equal(plan.assess(updated).ok, false);
  updated.evidence.ref = "figure-2";
  assert.equal(plan.assess({...updated, assumption: initial.assumption}).ok, false);
  assert.equal(plan.assess({...updated, required:["design"]}).ok, false);
  assert.equal(plan.revision, 2);
});

test("uncertain results require a new check and exploration ends at the cap", () => {
  const plan = new Reassessment();
  plan.assess(initial);
  for (let i=1; i<=5; i++) {
    const next = {...initial, revision:i, evidence:{ref:"source-"+i, observation:"unresolved", outcome:"inconclusive" as const}};
    if (i===1) assert.equal(plan.assess(next).ok, false);
    const result = plan.assess({...next, test:"check "+i});
    assert.ok(result.ok);
    assert.equal(result.next, i===5 ? "stop_optional" : "check_direct");
  }
  assert.equal(plan.assess({...revision, revision:6}).ok,false);
});

test("closed input, independent state and zero additional benefit", () => {
  for (const bad of [{authority:true}, {test:" "}, {required:[]}, {candidates:Array(9).fill(role("a","b"))},
    {candidates:[{...role("a","b"), likelihood:0.99}]}])
    assert.equal(Value.Check(Assessment, {...initial, ...bad}),false);
  const plan = new Reassessment();
  assert.equal(plan.assess(revision).ok,false);
  const result = plan.assess({...initial, covered:initial.required});
  assert.ok(result.ok);
  assert.equal(result.next,"no_extra_agent");
  const gap = new Reassessment().assess({...initial, candidates:[], direct:[]});
  assert.ok(gap.ok);
  assert.equal(gap.next,"report_gaps");
});

test("coverage survives role renaming, reordered inputs and a shared check", () => {
  for (const a of "abc") for (const b of "abc") for (const c of "abc") {
    if (new Set([a,b,c]).size !== 3) continue;
    const candidates = [
      { ...role(a, "design"), check: "Inspect  protocol" },
      { ...role(b, "design"), check: "audit allocation" },
      { ...role(c, "statistics"), check: "inspect protocol" },
    ];
    for (const order of [candidates, [...candidates].reverse()]) {
      const result = new Reassessment().assess({ ...initial, required:["design","statistics"],
        covered:[], direct:[], candidates:order });
      assert.ok(result.ok);
      assert.deepEqual(result.unresolved, []);
      assert.deepEqual(result.options.filter(o => o.reason === "consider").map(o => o.role), [b,c]);
    }
  }
});

test("maximum distinct coverage comes before margin, then stronger margins win", () => {
  const candidates = [
    { ...role("first","design"), check:"shared" },
    { ...role("alternative","design"), overhead:"medium" as const },
    { ...role("other","statistics"), check:"shared", overhead:"medium" as const },
  ];
  const run = (extra: ReturnType<typeof role>[]) => {
    const result = new Reassessment().assess({ ...initial, covered:[], candidates:[...candidates,...extra] });
    assert.ok(result.ok);
    return result.options.filter(o => o.reason === "consider").map(o => o.role);
  };
  assert.deepEqual(run([]), ["alternative","other"]);
  assert.deepEqual(run([role("strong","statistics")]), ["first","strong"]);
});
