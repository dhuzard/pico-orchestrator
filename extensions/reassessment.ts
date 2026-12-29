/** A single active decision per parent. Advice only, never a route or a worker permission. */
import { Type, type Static } from "typebox";

const label = Type.String({ pattern: "^[a-z][a-z0-9_-]{0,47}$" });
const fact = Type.String({ minLength: 1, maxLength: 240, pattern: "\\S" });
const level = Type.Union([Type.Literal("low"), Type.Literal("medium"), Type.Literal("high")]);
const candidate = Type.Object({
  role: label, expertise: label, check: fact,
  impact: level, likelihood: level, overhead: level,
  available: Type.Boolean(),
}, { additionalProperties: false });
export const Assessment = Type.Object({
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

export class Reassessment {
  private current?: Input;
  private seen = new Set<string>();
  private rejected = new Set<string>();
  private challenge = false;

  get revision() { return this.seen.size; }
  flagReview() { if (this.current) this.challenge = true; }
  summary() {
    return this.current ? { revision: this.revision, review_pending: this.challenge,
      remaining: 6 - this.revision } : undefined;
  }

  assess(input: Input) {
    const prev = this.current;
    const evidence = input.evidence;
    const fail = (error: string) => ({ ok: false as const, error, revision: this.revision });
    if (input.revision !== this.revision) return fail("Stale revision. Read status before updating.");
    if (this.revision >= 6) return fail("Assessment limit reached. End optional exploration and report unresolved gaps.");
    if (!!prev !== !!evidence) return fail("Begin without evidence. Each update needs the previous test's evidence.");
    const id = evidence ? JSON.stringify([key(evidence.ref), key(evidence.observation)]) : "initial";
    if (this.seen.has(id)) return fail("Repeated evidence. Use a distinct observation or report uncertainty.");
    const changed = evidence?.outcome === "contradicts";
    if (this.rejected.has(key(input.assumption)) ||
        (prev && changed && (key(input.assumption) === key(prev.assumption) || key(input.test) === key(prev.test))))
      return fail("Retire the contradicted assumption and propose a different discriminating test.");
    if (prev && evidence?.outcome === "inconclusive" && key(input.test) === key(prev.test))
      return fail("The previous check was inconclusive. Change the test or report the gap.");
    if (input.candidates.length > 8) return fail("At most eight candidate roles.");
    if (new Set(input.candidates.map(c => c.role)).size !== input.candidates.length)
      return fail("Give each candidate a distinct role.");

    if (prev && !changed && prev.required.some(s => !input.required.includes(s) && !input.covered.includes(s)))
      return fail("Account for prior expertise gaps. Keep them required or document coverage.");
    const missing = [...new Set(input.required)].filter(s => !input.covered.includes(s));
    const direct = missing.filter(s => input.direct.includes(s));
    const ranked = input.candidates.map(c => {
      const { benefit, margin } = estimate(c);
      const reason = !missing.includes(c.expertise) ? "no_gap" : direct.includes(c.expertise) ? "direct_check"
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
    if (prev && changed) this.rejected.add(key(prev.assumption));
    const previousGaps = prev?.required.filter(s => !prev.covered.includes(s)) ?? [];
    this.current = structuredClone(input);
    this.seen.add(id);
    this.challenge = false;
    const next = this.revision === 6 ? "stop_optional" : direct.length ? "check_direct"
      : selected.size ? "evaluate_with_route_task" : unresolved.length ? "report_gaps" : "no_extra_agent";
    return { ok: true as const, revision: this.revision, remaining: 6 - this.revision,
      change: changed ? "replace_assumption" : !prev ? "initial" : evidence?.outcome === "inconclusive" ? "change_test" : "update",
      missing, direct, options, unresolved, next,
      newly_missing: missing.filter(s => !previousGaps.includes(s)),
      now_covered: previousGaps.filter(s => input.covered.includes(s)),
      retired: previousGaps.filter(s => !input.required.includes(s) && !input.covered.includes(s)) };
  }
}
