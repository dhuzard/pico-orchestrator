/** A single active decision per parent. Advice only, never a route or a worker permission. */
import { createHash } from "node:crypto";
import { Value } from "typebox/value";
import { Type, type Static } from "typebox";

const label = Type.String({ pattern: "^[a-z][a-z0-9_-]{0,47}$" });
const fact = Type.String({ minLength: 1, maxLength: 240, pattern: "\\S" });
const level = Type.Union([Type.Literal("low"), Type.Literal("medium"), Type.Literal("high")]);
const candidate = Type.Object({
  role: label, expertise: label, check: fact,
  impact: level, likelihood: level, overhead: level,
  available: Type.Boolean(),
  needs: Type.Optional(Type.Array(Type.String({ minLength: 1, maxLength: 128 }),
    { maxItems: 8, uniqueItems: true })),
}, { additionalProperties: false });
const prediction = Type.Object({ hypothesis:label, predicts:label }, {additionalProperties:false});
const experiment = Type.Object({
  id:label, effort:level, predictions:Type.Array(prediction,{minItems:2,maxItems:8}),
}, {additionalProperties:false});
export const Assessment = Type.Object({
  experiments: Type.Optional(Type.Array(experiment,{minItems:1,maxItems:8})),
  observed: Type.Optional(Type.Object({id:label, outcome:label},{additionalProperties:false})),
  source_digest: Type.Optional(Type.String({ pattern: "^[a-f0-9]{64}$" })),
  revision: Type.Integer({ minimum: 0, maximum: 6 }),
  assumption: fact, test: fact,
  required: Type.Array(label, { maxItems: 8, minItems: 1 }),
  covered: Type.Array(label, { maxItems: 8 }),
  direct: Type.Array(label, { maxItems: 8, description: "Gaps resolvable by a direct deterministic check" }),
  candidates: Type.Array(candidate, { maxItems: 8 }),
  evidence: Type.Optional(Type.Object({
    ref: fact, observation: fact,
    outcome: Type.Union([Type.Literal("supports"), Type.Literal("contradicts"), Type.Literal("inconclusive")]),
  }, { additionalProperties: false })),
}, { additionalProperties: false });

type Input = Static<typeof Assessment>;
const compare = (a: string, b: string) => a < b ? -1 : a > b ? 1 : 0;
const key = (s: string) => s.trim().toLowerCase().replace(/\s+/g, " ");

// Ordinal triage, not a measured probability or a substitute for delegation policy.
const levels = ["low", "medium", "high"] as const;
function estimate(c: Input["candidates"][number]) {
  const value = Math.min(levels.indexOf(c.impact), levels.indexOf(c.likelihood));
  return { benefit: levels[value], margin: value - levels.indexOf(c.overhead) };
}

// At most eight candidates, hence at most 256 subsets. Each role can cover
// one gap, and the same check cannot be counted twice. Prefer more strong
// margins among equally complete assignments. Input order is irrelevant.
function assign(options: { expertise: string; check: string; margin: number; reason: string }[]) {
  let best = 0, coverage = 0, strong = 0;
  for (let mask = 1; mask < 2 ** options.length; mask++) {
    const gaps = new Set<string>(), checks = new Set<string>();
    let high = 0, valid = true;
    for (const [i, option] of options.entries()) {
      if (!(mask & (1 << i))) continue;
      if (option.reason !== "consider" || gaps.has(option.expertise) || checks.has(option.check)) {
        valid = false;
        break;
      }
      gaps.add(option.expertise);
      checks.add(option.check);
      if (option.margin === 2) high++;
    }
    if (valid && (gaps.size > coverage || (gaps.size === coverage && high > strong))) {
      best = mask;
      coverage = gaps.size;
      strong = high;
    }
  }
  return best;
}

const hash = Type.String({ pattern: "^[a-f0-9]{64}$" });
const fingerprint = (text: string) => createHash("sha256").update(key(text).replace(/[.!?]+$/, "")).digest("hex");
// Prefer the test with the smallest worst-case surviving group. Effort
// breaks ties. This uses categorical predictions, with no invented priors.
function choose(tests: Static<typeof experiment>[]) {
  const worst = (t: Static<typeof experiment>) => Math.max(...t.predictions.map(p =>
    t.predictions.filter(q => q.predicts === p.predicts).length));
  return tests.filter(t => worst(t) < t.predictions.length).sort((a,b) =>
    worst(a) - worst(b) || levels.indexOf(a.effort) - levels.indexOf(b.effort) || compare(a.id,b.id))[0];
}
const State = Type.Object({
  pending: Type.Optional(experiment),
  rivals: Type.Optional(Type.Array(label,{maxItems:8})),
  assumption: hash, test: hash, required: Type.Array(label, { maxItems:8 }),
  covered: Type.Array(label, { maxItems:8 }), source_digest: Type.Optional(hash),
}, {additionalProperties:false});
const Snapshot = Type.Object({
  version: Type.Literal(1), current: State, challenge: Type.Boolean(),
  seen: Type.Array(hash, {minItems:1, maxItems:6, uniqueItems:true}),
  rejected: Type.Array(hash, {maxItems:6}),
}, {additionalProperties:false});

export class Reassessment {
  private current?: Static<typeof State>;
  private seen = new Set<string>();
  private rejected = new Set<string>();
  private challenge = false;

  snapshot() {
    return this.current && { version:1, current:structuredClone(this.current), challenge:this.challenge,
      seen:[...this.seen], rejected:[...this.rejected] };
  }
  restore(data: unknown) {
    if (!Value.Check(Snapshot, data)) return false;
    this.current = structuredClone(data.current);
    this.challenge = data.challenge;
    this.seen = new Set(data.seen);
    this.rejected = new Set(data.rejected);
    return true;
  }
  get revision() { return this.seen.size; }
  flagReview() { if (this.current) this.challenge = true; }
  summary() {
    return this.current ? { revision: this.revision, review_pending: this.challenge,
      remaining: 6 - this.revision, required:this.current.required, covered:this.current.covered,
      pending:this.current.pending, rivals:this.current.rivals, source_digest:this.current.source_digest, claim_id:this.current.assumption } : undefined;
  }

  assess(input: Input, capabilities = new Set<string>(), allowWorkers = true) {
    const prev = this.current;
    const evidence = input.evidence;
    const fail = (error: string) => ({ ok: false as const, error, revision: this.revision });
    if (input.revision !== this.revision) return fail("Stale revision. Read status before updating.");
    if (this.revision >= 6) return fail("Assessment limit reached. End optional exploration and report unresolved gaps.");
    if (!!prev !== !!evidence) return fail("Begin without evidence. Each update needs the previous test's evidence.");
    if (prev?.source_digest && !input.source_digest) return fail("Keep the source digest bound on updates.");
    const invalidated = !!prev && prev.source_digest !== input.source_digest;
    if (invalidated && input.covered.length) return fail("Clear prior coverage and recheck changed sources.");
    const id = fingerprint(JSON.stringify([input.source_digest, evidence && fingerprint(evidence.ref),
      evidence && fingerprint(evidence.observation)]));
    if (this.seen.has(id)) return fail("Repeated evidence. Use a distinct observation or report uncertainty.");
    const changed = evidence?.outcome === "contradicts";
    if (this.rejected.has(fingerprint(input.assumption)) ||
        (prev && changed && (fingerprint(input.assumption) === prev.assumption || fingerprint(input.test) === prev.test)))
      return fail("Retire the contradicted assumption and propose a different discriminating test.");
    if (prev && evidence?.outcome === "inconclusive" && fingerprint(input.test) === prev.test)
      return fail("The previous check was inconclusive. Change the test or report the gap.");
    if (input.candidates.length > 8) return fail("At most eight candidate roles.");
    if (new Set(input.candidates.map(c => c.role)).size !== input.candidates.length)
      return fail("Give each candidate a distinct role.");

    if (prev && prev.required.some(s => !input.required.includes(s)))
      return fail("Account for prior expertise gaps. Keep them required or document coverage.");
    let rivals = prev?.rivals;
    let pending = prev?.pending;
    if (input.observed) {
      if (!pending || input.observed.id !== pending.id || !evidence || invalidated)
        return fail("Observation requires a previously selected test on unchanged sources.");
      rivals = pending.predictions.filter(p => p.predicts === input.observed?.outcome).map(p => p.hypothesis);
      pending = undefined;
    }
    if (invalidated) { pending = undefined; rivals = undefined; }
    if (input.experiments) {
      if (pending) return fail("Resolve the selected test before replacing its predictions.");
      if (new Set(input.experiments.map(t => t.id)).size !== input.experiments.length)
        return fail("Test identifiers must be distinct.");
      for (const t of input.experiments) {
        const ids = t.predictions.map(p => p.hypothesis);
        rivals ??= ids;
        if (new Set(ids).size !== ids.length || ids.length !== rivals.length || rivals.some(r => !ids.includes(r)))
          return fail("Each test needs exactly one prediction per surviving hypothesis.");
      }
      pending = choose(input.experiments);
    }
    const missing = [...new Set(input.required)].filter(s => !input.covered.includes(s));
    const direct = missing.filter(s => input.direct.includes(s));
    const ranked = input.candidates.map(c => {
      const { benefit, margin } = estimate(c);
      const reason = !missing.includes(c.expertise) ? "no_gap" : direct.includes(c.expertise) ? "direct_check"
        : !allowWorkers ? "restricted" : c.needs?.some(name => !capabilities.has(name)) ? "missing_capability"
        : !c.available ? "unavailable" : margin <= 0 ? "overhead" : "consider";
      return { role: c.role, expertise: c.expertise, check: key(c.check), benefit, overhead: c.overhead, margin, reason };
    }).sort((a,b) => b.margin - a.margin || compare(a.expertise, b.expertise) ||
      compare(a.check, b.check) || compare(a.role, b.role));
    const assignment = assign(ranked);
    const selected = new Set<string>();
    const options = ranked.map(({margin, check, ...item}, i) => {
      if (assignment & (1 << i)) selected.add(item.expertise);
      else if (item.reason === "consider") item.reason = "overlap";
      return item;
    });
    const unresolved = missing.filter(s => !direct.includes(s) && !selected.has(s));
    if (prev && changed) this.rejected.add(prev.assumption);
    const previousGaps = prev?.required.filter(s => !prev.covered.includes(s)) ?? [];
    this.current = {pending:structuredClone(pending), rivals, assumption:fingerprint(input.assumption), test:fingerprint(input.test),
      required:[...input.required], covered:[...input.covered], source_digest:input.source_digest};
    this.seen.add(id);
    this.challenge = false;
    const next = this.revision === 6 ? "stop_optional" : direct.length ? "check_direct"
      : selected.size ? "evaluate_with_route_task" : unresolved.length ? "report_gaps" : "no_extra_agent";
    return { ok: true as const, revision: this.revision, remaining: 6 - this.revision,
      change: changed ? "replace_assumption" : !prev ? "initial" : evidence?.outcome === "inconclusive" ? "change_test" : "update",
      missing, direct, options, unresolved, next, invalidated,
      competing: rivals && {survivors:rivals, selected:pending?.id,
        status: !rivals.length ? "none_fit" : rivals.length === 1 ? "one_consistent" : pending ? "test_pending" : "unresolved"},
       claim_id:this.current.assumption, evidence_id:id,
      newly_missing: missing.filter(s => !previousGaps.includes(s)),
      now_covered: previousGaps.filter(s => input.covered.includes(s)),
      retired: previousGaps.filter(s => !input.required.includes(s) && !input.covered.includes(s)) };
  }
}
