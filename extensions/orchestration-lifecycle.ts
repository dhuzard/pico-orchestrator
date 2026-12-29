/** Parent-run trace and backend readiness boundary for /orchestrate. */
import { setTimeout as delay } from "node:timers/promises";
import { spawn } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { realpathSync } from "node:fs";
import { hostname } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type, type TObject, type TSchema } from "typebox";
import { isPeer, makePacket, PEERS, peerBackend, runPeerReview, type Packet, type PeerPlan } from "./peer-review.ts";
import { classifyClaudeInvocationError, resolveClaudeBackendModel } from "./claude-backend-adapter.ts";
import { detectWorkerSandbox, inGitDirectory, runClaudeWorker, WorkerConfigError, workerSandboxConfig } from "./claude-worker.ts";
import type { ClaudeWorkerOutcome, ClaudeWorkerPlan, SandboxProbe, WorkerSandboxConfig } from "./claude-worker.ts";
import { Assessment, Reassessment } from "./reassessment.ts";
import { initialBudgetState, observeContext } from "./context-budget.ts";
import type { BudgetState } from "./context-budget.ts";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const DELIVERY = join(ROOT, "tools", "orchestrate_delivery.py");
const PARENT = join(ROOT, "tools", "parent_orchestration.py");
const PREFLIGHT = join(ROOT, "tools", "backend_preflight.py");
const SESSION_SCOPE = join(ROOT, "tools", "session_scope.py");
const CONTEXT = join(ROOT, "tools", "context_budget.py");
const AUTONOMY = join(ROOT, "tools", "autonomy_policy.py");
const WORKER_SANDBOX_POLICY = join(ROOT, "tools", "worker_sandbox_policy.py");
const LEASE = join(ROOT, "tools", "run_lease.py");
const DIFF_FLOORS = join(ROOT, "tools", "diff_floor_check.py");
const DIFF_UNDERRATED = "CLASSIFICATION_UNDERRATED_BY_DIFF";
const DIFF_UNVERIFIABLE = "CLASSIFICATION_DIFF_UNVERIFIABLE";
/** Renewal period of the single-owner run lease (tools/run_lease.py; default expiry 300 s). */
export const LEASE_HEARTBEAT_MS = 60_000;
/** Lease expiry assumed until the lease tool reports one. */
export const DEFAULT_LEASE_TTL_MS = 300_000;
/** Stop acting this long before the lease could expire without a successful renewal. */
export const LEASE_SAFETY_MARGIN_MS = 60_000;
/** Lease answers meaning another process now owns the run: this process detaches from it. */
const LEASE_LOST = new Set(["RUN_LEASE_LOST", "RUN_LEASE_NOT_HELD", "RUN_LEASE_PID_MISMATCH"]);
const LEASE_OWNER = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
const LEASE_STATE = Symbol.for("pico.orchestration.lease");
const OWNER_ENV = "PI_ORCHESTRATION_LEASE_OWNER";
/** Parent refusals of a worker override that leave the record unchanged; they must never block the run. */
const HARMLESS_REFUSALS = new Set(["PARENT_WORKER_RECODE_REPEATED", "PARENT_WORKER_OVERRIDE_LIMIT"]);
/** Also harmless, but only for a worker the extension itself recorded: the lead restating it the old way. */
const RESTATEMENT_REFUSALS = new Set(["PARENT_EVENT_CONFLICT", "PARENT_WORKER_TRANSITION_INVALID"]);
const WORKER_TOOLS = new Set([...PEERS.keys(), "AskClaude", "ClaudeWorker", "spawn_subagent", "message_subagent"]);
const CLAUDE_TOOLS = new Set(["AskClaude", "ClaudeWorker"]);
function withoutAutomaticMarks(event: Json): Json {
  const { only_if_open: _a, auto_recorded: _b, ...rest } = event;
  return rest;
}
const MARKER = "PI_ORCHESTRATION_RUN_V1";
const SESSION_ENTRY = "pi-orchestration-parent-v1";
const MAX_OUTPUT = 256 * 1024;
const COMMAND_TIMEOUT_MS = 30_000;
/** After a helper timeout, how long its process group has to stop after SIGTERM before SIGKILL. */
const KILL_GRACE_MS = 1_000;
/**
 * Budget of one parent-checkout snapshot, separate from the generic helper timeout: on a large or slow checkout
 * (for example under /mnt/c on WSL) the helper's several Git commands can approach the generic 30 s. The helper
 * gets a shorter deadline of its own (`snapshotHelperDeadlineMs`) so a slow Git command is reported as a typed
 * failure before this outer timeout fires. Operators may set PI_ORCHESTRATION_SNAPSHOT_TIMEOUT_MS.
 */
export const DEFAULT_SNAPSHOT_TIMEOUT_MS = 120_000;
export const MIN_SNAPSHOT_TIMEOUT_MS = 1_000;
export const MAX_SNAPSHOT_TIMEOUT_MS = 600_000;
const SNAPSHOT_TIMEOUT_ENV = "PI_ORCHESTRATION_SNAPSHOT_TIMEOUT_MS";
const SCOPE_VIOLATION = "WORKER_SCOPE_VIOLATION";
const SCOPE_UNVERIFIABLE = "WORKER_SCOPE_UNVERIFIABLE";
type ScopeCode = typeof SCOPE_VIOLATION | typeof SCOPE_UNVERIFIABLE;
/** The helper's own deadline inside an outer snapshot budget: room to report its failure before being killed. */
export function snapshotHelperDeadlineMs(timeoutMs: number): number {
  return timeoutMs - Math.min(10_000, Math.max(250, Math.floor(timeoutMs / 5)));
}
/** Effective snapshot budget: an explicit option, else a valid env override, else the default. */
export function snapshotTimeoutMs(option?: number, env: NodeJS.ProcessEnv = process.env): number {
  const valid = (value: number) => Number.isInteger(value) && value >= MIN_SNAPSHOT_TIMEOUT_MS && value <= MAX_SNAPSHOT_TIMEOUT_MS;
  if (option !== undefined) {
    if (!valid(option)) throw new RangeError(`snapshot timeout must be an integer in [${MIN_SNAPSHOT_TIMEOUT_MS}, ${MAX_SNAPSHOT_TIMEOUT_MS}] ms`);
    return option;
  }
  const raw = env[SNAPSHOT_TIMEOUT_ENV];
  if (raw !== undefined && /^\d{1,7}$/.test(raw) && valid(Number(raw))) return Number(raw);
  if (raw !== undefined) {
    process.stderr.write(`[orchestration-lifecycle] ${JSON.stringify({ component: "worker_scope", operation: "configure",
      error_code: "SNAPSHOT_TIMEOUT_INVALID", effective_timeout_ms: DEFAULT_SNAPSHOT_TIMEOUT_MS })}\n`);
  }
  return DEFAULT_SNAPSHOT_TIMEOUT_MS;
}
const PHASE_STATUS = Type.Union([Type.Literal("not_started"), Type.Literal("in_progress"),
  Type.Literal("completed"), Type.Literal("blocked"), Type.Literal("failed"), Type.Literal("partial")]);
const WORKER_STATUS = Type.Union([Type.Literal("not_started"), Type.Literal("in_progress"),
  Type.Literal("completed"), Type.Literal("blocked"), Type.Literal("failed")]);
const ROUTE = Type.Union([Type.Literal("CODEX"), Type.Literal("CLAUDE"),
  Type.Literal("CLAUDE_CODEX"), Type.Literal("CODEX_CLAUDE_CODEX")]);
/**
 * The closed set of reasoning efforts a route result may assign to a step. It
 * is the only place the lifecycle names efforts: capacity tiers are never
 * named here (models are resolved generically through the route's
 * backend_bindings), so adding tiers or efforts only extends this constant.
 */
export const REASONING_EFFORTS: readonly string[] = ["low", "medium", "high"];
const EFFORT = Type.Union(REASONING_EFFORTS.map((effort) => Type.Literal(effort)));
/** Default `limits.parallel_tasks` when the target has no .pi/autonomy.yaml. */
const DEFAULT_PARALLEL_TASKS = 3;
/** Lead-call limit: set by the launcher (or the operator) in the environment, else by .pi/autonomy.yaml. */
const LEAD_LIMIT_ENV = "PI_ORCHESTRATION_MAX_LEAD_CALLS";
const LEAD_LIMIT_SOURCE_ENV = "PI_ORCHESTRATION_MAX_LEAD_CALLS_SOURCE";
const LEAD_WARN_ENV = "PI_ORCHESTRATION_LEAD_CALLS_WARN_AT";
const LEAD_LIMIT_SOURCES = new Set(["cli", "task", "manifest", "policy"]);
/**
 * Repeated ineffective actions: how many retries a step gets after the same structured failure (task, step,
 * route epoch, failure code, checkout HEAD, declared-input digest) before it is blocked with
 * REPEATED_INEFFECTIVE_ACTION. The launcher sets the environment; otherwise .pi/autonomy.yaml, else the default.
 */
const FAILURE_BUDGET_ENV = "PI_ORCHESTRATION_FAILURE_RETRY_BUDGET";
const FAILURE_BUDGET_SOURCE_ENV = "PI_ORCHESTRATION_FAILURE_RETRY_BUDGET_SOURCE";
const INPUTS_DIGEST_ENV = "PI_ORCHESTRATION_INPUTS_DIGEST";
const FAILURE_BUDGET_SOURCES = new Set(["cli", "task", "manifest", "policy"]);
export const DEFAULT_FAILURE_RETRY_BUDGET = 2;
const FAILURE_CODE = /^[A-Z][A-Z0-9_]{0,99}$/;
/** Lead calls allowed after the limit is reached, so the lead can record an explicit outcome. */
export const LEAD_CALL_GRACE = 2;
/** Longest wait for aborted workers to settle before the stop checkpoint and lease release. */
const LEAD_STOP_SETTLE_MS = 5000;
const TAG_ID = "[A-Za-z0-9][A-Za-z0-9_.-]{0,127}";
const LABEL_TAG = new RegExp(`^(${TAG_ID}):(${TAG_ID})$`);
const EXCERPT_CHARS = 300;
const SUMMARY_CHARS = 600;
const GOAL_CHARS = 200;
/**
 * Single-line, control-free text, cut generously (8x the recorded size). The recorder masks secret-like text in
 * this wider window first and only then cuts to the recorded size, so a token straddling that cut is masked whole.
 */
function rawWindow(value: string, recorded: number): string {
  return value.replace(/\u001b\[[0-9;?]*[ -/]*[@-~]/g, "").replace(/[\u0000-\u001f\u007f-\u009f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, recorded * 8);
}
/** The goal line of a worker contract ("Goal: ..."), and the rest of it after the task tag and that line. */
function contractParts(contract: string): { goal?: string; excerpt: string } {
  let body = contract.replace(PROMPT_TAG, "").trim();
  const goal = /^[ \t]*Goal:[ \t]*(.+)$/im.exec(body);
  if (goal) body = `${body.slice(0, goal.index)}\n${body.slice(goal.index + goal[0].length)}`.trim();
  return { goal: goal?.[1], excerpt: body };
}
/** The commit a worker result reports ("commit abc1234", "at 244fea7", or a bare 40-hex id), if any. */
function reportedCommit(text: string): string | undefined {
  const keyed = /\b(?:commit(?:ted)?|sha|HEAD)\b[^0-9a-f]{0,12}([0-9a-f]{7,40})\b/i.exec(text)
    ?? /\b(?:at|as)\s+([0-9a-f]{7,40})\b(?=[\s;,.)]|$)/i.exec(text) ?? /\b([0-9a-f]{40})\b/.exec(text);
  return keyed ? keyed[1].toLowerCase() : undefined;
}
const PROMPT_TAG = new RegExp(`^\\s*\\[pico-task (${TAG_ID}):(${TAG_ID})\\]`);
const ESCALATION = Type.Union(["FAILED_ATTEMPTS", "REVIEW_FINDINGS", "AMBIGUITY", "ARCHITECTURE",
  "SECURITY_SENSITIVE", "SEMANTIC_RISK", "CONTEXT_BUDGET"].map((reason) => Type.Literal(reason)));
const SCORE = Type.Integer({ minimum: 0, maximum: 10 });
const ROUTING_SUMMARY = Type.Object({
  task_type: Type.String(), ambiguity: SCORE,
  ambiguity_dimensions: Type.Optional(Type.Record(Type.String(), SCORE)),
  work_profile: Type.Optional(Type.Record(Type.String(), SCORE)),
  failure_cost: Type.String(), semantic_correctness: Type.String(),
  diagnosis_required: Type.Boolean(), implementation_scope: Type.String(),
  signals: Type.Array(Type.String()), matches: Type.Array(ROUTE), fallback_applied: Type.Boolean(),
  assignments: Type.Array(Type.Object({ step_id: Type.String(), role: Type.String(),
    family: Type.String(), capacity_tier: Type.String(), ambiguity_capacity: SCORE,
    rule: Type.Union([Type.String(), Type.Null()]) }, { additionalProperties: false })),
}, { additionalProperties: false });
const EVENT = Type.Union([
  Type.Object({ kind: Type.Literal("escalation"), phase: Type.String(),
    from_route: ROUTE, to_route: ROUTE, reason: ESCALATION }, { additionalProperties: false }),
  Type.Object({ kind: Type.Literal("phase"), phase: Type.String(), status: PHASE_STATUS,
    route: Type.Optional(ROUTE), policy_version: Type.Optional(Type.Integer({ minimum: 1 })),
    routing: Type.Optional(ROUTING_SUMMARY), blocker_code: Type.Optional(Type.String()),
    escalation_reason: Type.Optional(ESCALATION) },
    { additionalProperties: false }),
  Type.Object({ kind: Type.Literal("worker"), phase: Type.String(), step_id: Type.String(),
    status: WORKER_STATUS, model: Type.Optional(Type.String()), backend: Type.Optional(Type.String()),
    backend_model: Type.Optional(Type.String()), reasoning_effort: Type.Optional(EFFORT),
    blocker_code: Type.Optional(Type.String()),
    installed_backend_version: Type.Optional(Type.String()),
    required_backend_version: Type.Optional(Type.String()) }, { additionalProperties: false }),
  Type.Object({ kind: Type.Literal("child"), phase: Type.String(), run_id: Type.String() },
    { additionalProperties: false }),
  Type.Object({ kind: Type.Literal("mutation"), github: Type.Optional(Type.Integer({ minimum: 0 })),
    code: Type.Optional(Type.Integer({ minimum: 0 })) }, { additionalProperties: false }),
  Type.Object({ kind: Type.Literal("interaction"), type: Type.Union([Type.Literal("directive"),
    Type.Literal("feedback"), Type.Literal("decision")]), summary: Type.String({ minLength: 1, maxLength: 180 }),
    task_id: Type.String({ pattern: `^${TAG_ID}$` }), step_id: Type.String({ pattern: `^${TAG_ID}$` }),
    subagent_id: Type.Optional(Type.String({ pattern: `^${TAG_ID}$` })),
    reply_to: Type.Optional(Type.Integer({ minimum: 1 })) }, { additionalProperties: false }),
]);

/**
 * Pi 1.3's non-strict Anthropic adapter forwards only root properties/required,
 * dropping a bare anyOf. Project the object branches for the model while keeping
 * the full union authoritative for local validation and TypeScript narrowing.
 * Each projected property admits exactly its branch schemas; only fields required
 * in every branch are globally required. Per-action requirements stay in anyOf.
 */
function providerObjectUnion<T extends TObject[]>(variants: [...T]) {
  const fields = new Map<string, TSchema[]>();
  for (const variant of variants) {
    for (const [name, schema] of Object.entries(variant.properties)) {
      const schemas = fields.get(name) ?? [];
      if (!schemas.includes(schema)) schemas.push(schema);
      fields.set(name, schemas);
    }
  }
  return Type.Union(variants, {
    type: "object",
    properties: Object.fromEntries([...fields].map(([name, schemas]) =>
      [name, schemas.length === 1 ? schemas[0] : Type.Union(schemas)])),
    required: (variants[0]?.required ?? []).filter((name) =>
      variants.every((variant) => variant.required?.includes(name))),
    additionalProperties: false,
  });
}

type Json = Record<string, unknown>;

/** Only the owned run record can confirm a direct command, including after resume. */
function directStatus(delivery: Json | undefined): string {
  if (!delivery) return "";
  const { requested_mode: _requested, ...effective } = delivery;
  const prefix = " Direct delivery " + JSON.stringify(effective) + ".";
  if (delivery.local_blocker) return prefix + " Target policy restricts this run to read-only work.";
  return prefix + " The direct objective authorizes local worktrees and commits for requested changes, " +
    "including research artifacts and repairs. No extra grant or policy file is needed. Read-only tasks stay read-only." +
    (delivery.mode === "local" ? " Finish locally after validation. No GitHub writes." : "");
}
type CheckoutSnapshot = { digest: string; status: string[]; statusCount: number };
/** Why a parent-checkout snapshot could not be taken: metadata only, never Git output, paths or file contents. */
type SnapshotFailure = { operation: string; suboperation: string | null; error_kind: string; exit_code: number | null;
  signal: string | number | null; errno: string | number | null; elapsed_ms: number; helper_elapsed_ms: number | null;
  deadline_ms: number; timeout_ms: number };
type SnapshotOutcome = { ok: true; snapshot: CheckoutSnapshot; elapsedMs: number } | { ok: false; failure: SnapshotFailure };
type Guard = { block: true; reason: string; terminate?: boolean } | undefined;
function python(): string { return process.env.PI_ROUTER_PYTHON ?? "python3"; }
function samePath(left: string, right: string): boolean {
  try { return realpathSync(left) === realpathSync(right); } catch { return false; }
}
function isWorktreeAdd(call: { toolName: string; input: Record<string, unknown> }): boolean {
  return (call.toolName === "bash" || call.toolName === "powershell") && typeof call.input.command === "string"
    && /\bgit\s+(?:-\S+\s+)*worktree\s+add\b/.test(call.input.command);
}
/** Lease identity of this Pi process; kept on globalThis so an extension reload keeps it. */
export type LeaseProcessState = { nonce: string; launcherOwner: string | null };
export function leaseProcessState(env: NodeJS.ProcessEnv = process.env): LeaseProcessState {
  const store = globalThis as unknown as Record<symbol, LeaseProcessState | undefined>;
  let state = store[LEASE_STATE];
  if (!state) {
    state = { nonce: randomBytes(6).toString("hex"), launcherOwner: null };
    store[LEASE_STATE] = state;
  }
  const handed = env[OWNER_ENV];
  if (handed !== undefined) {
    // Read once and removed, so tools, workers and nested Pi processes never inherit the owner.
    delete env[OWNER_ENV];
    if (LEASE_OWNER.test(handed)) state.launcherOwner = handed;
  }
  return state;
}

/**
 * Lease owner id of this Pi process for a session. A launcher (headless_run)
 * hands its own owner id down through PI_ORCHESTRATION_LEASE_OWNER; otherwise
 * host, pid, a per-process random nonce and the session make it stable across
 * a reload in the same process and distinct for any other process.
 */
export function leaseOwner(sessionId: string | null, launcherOwner: string | null, pid: number, host: string,
                           nonce: string): string {
  if (launcherOwner && LEASE_OWNER.test(launcherOwner)) return launcherOwner;
  const clean = (value: string, size: number) => value.replace(/[^A-Za-z0-9_.-]/g, "-").slice(0, size);
  return `pi-${clean(host || "host", 32)}-${pid}-${clean(nonce, 16)}-${clean(sessionId ?? "nosession", 40)}`.slice(0, 128);
}

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

function completionSummary(result: Json, runId: string): string {
  const metrics = (result.orchestration_metrics ?? {}) as Json;
  const parent = (result.parent_orchestration ?? {}) as Json;
  const context = (parent.context ?? {}) as Json;
  const usage = (context.worker_usage ?? {}) as Record<string, Json>;
  const workers = Object.values(usage).reduce((sum, entry) => sum + (count(entry.invocations) ?? 0), 0);
  const models = ((parent.phases ?? []) as Json[]).flatMap((phase) =>
    ((phase.workers ?? []) as Json[]).map((worker) => worker.model).filter((model): model is string => typeof model === "string"));
  const value = (item: unknown) => item === null || item === undefined ? "unknown" : String(item);
  const tracePath = typeof result.trace_path === "string" ? result.trace_path : `provenance/runs/${runId}.json`;
  return `Parent orchestration run ${runId} finalized.\n` +
    `Run stats: ${value(metrics.wall_clock_ms)} ms wall time; ${value(metrics.spawned_agents)} subagents spawned; ` +
    `${workers} worker calls; lead model ${value(metrics.lead_model)}; worker models ${models.length ? [...new Set(models)].join(", ") : "none observed"}; ` +
    `lead tokens ${value(metrics.lead_input_tokens)}/${value(metrics.lead_output_tokens)} input/output; ` +
    `worker tokens ${value(metrics.worker_input_tokens)}/${value(metrics.worker_output_tokens)} input/output; ` +
    `total tokens ${value(metrics.total_tokens)}.\n` +
    `Trace: ${tracePath}\n` +
    `Render it with: python3 ${join(ROOT, "tools", "backlog.py")} trace ${runId}`;
}

function assignment(route: Json, stepId: unknown): Json | undefined {
  const assignments = Array.isArray(route.capacity_assignments) ? route.capacity_assignments as Json[] : [];
  return assignments.find((item) => item.step_id === stepId);
}

/** Keep only policy metadata needed to explain a routed worker in the viewer. */
function routingSummary(route: Json): Json | null {
  const effective = ((route.classification as Json)?.effective ?? {}) as Json;
  const dimensionNames = ["outcome", "contract", "design", "evidence", "authority"];
  const modeNames = ["search", "analysis", "writing", "implementation", "verification", "coordination"];
  const scores = (value: unknown, names: string[]): Record<string, number> | undefined => {
    if (!value || typeof value !== "object") return undefined;
    const source = value as Json;
    if (!names.every((name) => count((source[name] as Json)?.level ?? source[name]) !== null)) return undefined;
    return Object.fromEntries(names.map((name) => [name, count((source[name] as Json)?.level ?? source[name])!])) as Record<string, number>;
  };
  const plan = ((route.execution_plan as Json)?.steps ?? []) as Json[];
  const assignments = plan.map((step) => {
    const selected = assignment(route, step.id) ?? {};
    const profile = (selected.selected_model_profile ?? {}) as Json;
    return { step_id: step.id, role: step.role, family: step.family,
      capacity_tier: selected.assigned_capacity_tier,
      ambiguity_capacity: profile.ambiguity_capacity, rule: selected.rule ?? null };
  });
  if (typeof effective.task_type !== "string" || count(effective.ambiguity) === null ||
      typeof effective.failure_cost !== "string" || typeof effective.semantic_correctness !== "string" ||
      typeof effective.diagnosis_required !== "boolean" || typeof effective.implementation_scope !== "string" ||
      !Array.isArray((route.matches as Json)?.effective) || typeof route.fallback_applied !== "boolean" ||
      assignments.some((item) => typeof item.step_id !== "string" || typeof item.role !== "string" ||
        typeof item.family !== "string" || typeof item.capacity_tier !== "string" ||
        count(item.ambiguity_capacity) === null)) return null;
  return { task_type: effective.task_type, ambiguity: effective.ambiguity,
    ...(scores(effective.ambiguity_assessment, dimensionNames) ?
      { ambiguity_dimensions: scores(effective.ambiguity_assessment, dimensionNames) } : {}),
    ...(scores(effective.work_profile, modeNames) ? { work_profile: scores(effective.work_profile, modeNames) } : {}),
    failure_cost: effective.failure_cost, semantic_correctness: effective.semantic_correctness,
    diagnosis_required: effective.diagnosis_required, implementation_scope: effective.implementation_scope,
    signals: ["assumptions_must_be_explicit", "security_sensitive", "destructive_operation", "cross_layer",
      "production_feature", "many_routine_decisions"].filter((key) => effective[key] === true).concat(
      effective.behavior_preservation === "required" ? ["behavior_preservation_required"] : []),
    matches: (route.matches as Json)?.effective, fallback_applied: route.fallback_applied,
    ...(Array.isArray(route.path_floor_matches) && route.path_floor_matches.length > 0
      ? { path_floor_matches: route.path_floor_matches } : {}),
    assignments };
}

/** Effort the routed plan assigned to a step; null when the result does not carry one. */
function assignedEffort(route: Json, stepId: unknown): string | null {
  const effort = assignment(route, stepId)?.assigned_reasoning_effort;
  return typeof effort === "string" && REASONING_EFFORTS.includes(effort) ? effort : null;
}

/** Canonical model bound to a step's assigned capacity tier, whatever tiers the policy defines. */
function assignedModel(route: Json, step: Json): string | null {
  const tier = assignment(route, step.id)?.assigned_capacity_tier;
  const bindings = (route.backend_bindings ?? {}) as Record<string, Json>;
  const family = typeof step.family === "string" ? bindings[step.family] : undefined;
  const models = (family?.capacity_models ?? {}) as Record<string, Json>;
  const model = typeof tier === "string" ? models[tier]?.model : undefined;
  return typeof model === "string" ? model : null;
}

/** One routed step the parent may launch a worker for. */
export type StepApproval = { id: string; family: string; model: string | null; effort: string | null;
  mode: "read" | "full"; dependencies?: string[]; backend?: Json };
/** Per-task approval created by a successful route_task + preflight; replaced only by re-routing that task. */
export type RouteApproval = { taskId: string; route: string; phase: string; worktreeReady: boolean;
  taskType: string | null; claudeBackend: Json | null; steps: Map<string, StepApproval>;
  /** The complete route_task result, re-validated by the post-diff path-floor check at integrate_begin. */
  result: Json;
  trio?: { done: Set<string>; packet?: Packet; decided: boolean; integrated?: boolean;
    blocker?: boolean; clear: Set<string>; reopening?: boolean };
};
export type Attribution = { taskId: string; stepId: string };
/** A ClaudeWorker run resolved by the guard from the task's route approval. */
type WorkerPlan = ClaudeWorkerPlan & { taskId: string; stepId: string; phase: string; canonical: string };

/** Blocker code of a failed ClaudeWorker run; backend text is classified only on explicit evidence. */
function workerBlocker(outcome: ClaudeWorkerOutcome): string {
  switch (outcome.error) {
    case "TIMEOUT": return "WORKER_TIMEOUT";
    case "ABORTED": return "WORKER_ABORTED";
    case "OUTPUT_LIMIT": return "WORKER_OUTPUT_LIMIT";
    case "SPAWN_FAILED": return "MODEL_BACKEND_UNAVAILABLE";
    case "CONFIG_INVALID": return "WORKER_CONFIG_INVALID";
    case "SANDBOX_UNAVAILABLE": return "WORKER_SANDBOX_UNAVAILABLE";
    default: return classifyClaudeInvocationError(outcome.text);
  }
}

/** Why the lead process stopped, classified from the lead model's final error; the provider text is never kept. */
export type LeadStop = { cause: "model_quota"; retryAfter: string | null };

// Quota, usage-limit and rate-limit wording, as pi's providers report it (see pi-ai's retry classifier). A
// rate limit only ends the run after pi's own retries are spent, so it is reported with the quota stop.
// "overloaded" (HTTP 529) is provider load, not the account's quota, and is not matched.
const LEAD_QUOTA = /usage.?limit|quota|insufficient_quota|rate.?limit|too many requests|\b429\b|out of budget|credit balance is too low|subscription_sharing_usage_limit_exceeded/i;
const MAX_RETRY_HORIZON_MS = 8 * 24 * 3600 * 1000;

/** UTC second-precision timestamp of a provider reset time, or null when none is stated or it is implausible. */
function resetTime(text: string, now: number): string | null {
  let at: number | null = null;
  const epoch = /usage limit reached\|(\d{10})\b/i.exec(text);
  const iso = /\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}))/.exec(text);
  const relative = /\b(?:try again|retry|resets?)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b/i.exec(text);
  if (epoch) at = Number(epoch[1]) * 1000;
  else if (iso) at = Date.parse(iso[1]);
  else if (relative) {
    const unit = relative[2].toLowerCase();
    const scale = unit.startsWith("h") ? 3600_000 : unit.startsWith("m") ? 60_000 : 1000;
    at = now + Number(relative[1]) * scale;
  }
  if (at === null || !Number.isFinite(at) || at <= now || at > now + MAX_RETRY_HORIZON_MS) return null;
  return new Date(Math.ceil(at / 1000) * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
}

/** Classify the lead model's final error; null when it is not a quota or rate-limit stop. */
export function classifyLeadStop(errorMessage: unknown, now: number): LeadStop | null {
  if (typeof errorMessage !== "string" || !LEAD_QUOTA.test(errorMessage)) return null;
  return { cause: "model_quota", retryAfter: resetTime(errorMessage, now) };
}

/**
 * Task/step a worker call claims. spawn_subagent uses `label: "<task_id>:<step_id>"`;
 * ClaudeWorker and AskClaude (which have no label) start their prompt with
 * `[pico-task <task_id>:<step_id>]`.
 */
export function workerAttribution(toolName: string, input: Record<string, unknown>): Attribution | null {
  if (isPeer(toolName) && typeof input.task_id === "string" && typeof input.step_id === "string")
    return { taskId: input.task_id, stepId: input.step_id };
  const match = toolName === "spawn_subagent" && typeof input.label === "string" ? LABEL_TAG.exec(input.label.trim())
    : CLAUDE_TOOLS.has(toolName) && typeof input.prompt === "string" ? PROMPT_TAG.exec(input.prompt) : null;
  return match ? { taskId: match[1], stepId: match[2] } : null;
}

/** Literal directory prefix of a relative path or glob, as segments; null when the entry is unsafe. */
function scopePrefix(entry: string): string[] | null {
  const path = entry.trim().replace(/\\/g, "/").replace(/^\.\//, "");
  if (!path || path.startsWith("/") || /^[A-Za-z]:/.test(path)) return null;
  const segments = path.split("/").filter((segment) => segment !== "" && segment !== ".");
  if (segments.includes("..")) return null;
  const glob = segments.findIndex((segment) => /[*?[\]{}]/.test(segment));
  return glob === -1 ? segments : segments.slice(0, glob);
}

/**
 * Conservative overlap of two write-scope entries: they overlap when one's
 * literal prefix contains the other's. `src/a/**` and `src/b/**` are disjoint;
 * `src/*.ts` overlaps everything under `src/`; `**` overlaps everything.
 */
export function scopesOverlap(left: string, right: string): boolean {
  const a = scopePrefix(left);
  const b = scopePrefix(right);
  if (!a || !b) return true;
  const shorter = a.length <= b.length ? a : b;
  const longer = shorter === a ? b : a;
  return shorter.every((segment, index) => longer[index] === segment);
}

/**
 * Run one JSON helper: JSON on stdin, one JSON object on stdout. Never rejects. A failure is a closed object with
 * metadata only -- `error_category` (Timeout, SpawnError, NonzeroExit, Signal, MalformedOutput, OutputTooLarge),
 * exit code, signal, elapsed monotonic milliseconds and the effective timeout -- and never stdout or stderr text.
 * The operation is the first argument, else the stdin `operation` (helpers such as session_scope take none).
 * The helper runs in its own process group: a timeout sends SIGTERM to the group, then SIGKILL after a grace period,
 * so Git or other descendants it started do not outlive it. A completion after the timeout is ignored.
 */
export function runJson(script: string, args: string[], input?: Json, timeoutMs = COMMAND_TIMEOUT_MS, abort?: AbortSignal): Promise<Json> {
  return new Promise((resolve) => {
    const started = performance.now();
    const operation = args[0] ?? (typeof input?.operation === "string" && /^[a-z_]{1,40}$/.test(input.operation)
      ? input.operation : "preflight");
    const failure = (category: string, extra: Json = {}): Json => ({ ok: false, component: "orchestration_subprocess",
      operation, error_category: category, exit_code: null, signal: null,
      elapsed_ms: Math.round(performance.now() - started), timeout_ms: timeoutMs, ...extra,
      orchestrator_root: ROOT, resource_path: script });
    const group = process.platform !== "win32";
    let child: ReturnType<typeof spawn>;
    try {
      child = spawn(python(), [script, ...args], { cwd: ROOT, stdio: ["pipe", "pipe", "pipe"], detached: group });
    } catch (error) {
      resolve(failure("SpawnError", { errno: (error as NodeJS.ErrnoException).code ?? null }));
      return;
    }
    const chunks: Buffer[] = [];
    let stdoutBytes = 0;
    let overflow = false;
    let settled = false;
    const signalGroup = (name: NodeJS.Signals) => {
      try {
        if (group && child.pid) process.kill(-child.pid, name); else child.kill(name);
      } catch { /* already gone */ }
    };
    const cancel = () => {
      if (settled) return;
      finish(failure("Cancelled"));
      signalGroup("SIGTERM");
      setTimeout(() => signalGroup("SIGKILL"), KILL_GRACE_MS).unref();
    };
    const finish = (result: Json) => {
      if (settled) return;
      settled = true;
      abort?.removeEventListener("abort", cancel);
      clearTimeout(timer);
      resolve(result);
    };
    const timer = setTimeout(() => {
      finish(failure("Timeout"));
      // Let the helper stop its own children first, then make sure nothing in the group survives.
      signalGroup("SIGTERM");
      setTimeout(() => signalGroup("SIGKILL"), KILL_GRACE_MS).unref();
    }, timeoutMs);
    child.stdout!.on("data", (part: Buffer) => {
      stdoutBytes += part.length;
      if (stdoutBytes > MAX_OUTPUT) {
        if (!overflow) { overflow = true; signalGroup("SIGKILL"); }
        return;
      }
      chunks.push(part);
    });
    // Drained and discarded: a helper that fills the stderr pipe must never stall into a timeout.
    child.stderr!.on("data", () => {});
    child.stdin!.on("error", () => {});
    child.on("error", (error) => finish(failure("SpawnError", { errno: (error as NodeJS.ErrnoException).code ?? null })));
    child.on("close", (code, signal) => {
      if (overflow) { finish(failure("OutputTooLarge", { exit_code: code, signal })); return; }
      let result: unknown;
      try { result = JSON.parse(Buffer.concat(chunks).toString("utf8")); } catch { result = undefined; }
      if (result === null || typeof result !== "object" || Array.isArray(result)) {
        const category = signal ? "Signal" : code === 0 ? "MalformedOutput" : "NonzeroExit";
        finish(failure(category, { exit_code: code, signal }));
        return;
      }
      const json = result as Json;
      finish(code === 0 || json.ok === false ? json
        : failure(signal ? "Signal" : "NonzeroExit", { exit_code: code, signal }));
    });
    if (abort?.aborted) { cancel(); return; }
    abort?.addEventListener("abort", cancel, { once: true });
    child.stdin!.end(input === undefined ? "" : JSON.stringify(input));
  });
}

export function createOrchestrationLifecycle(command: typeof runJson = runJson, clock: () => number = Date.now,
                                            sandboxProbe: SandboxProbe = detectWorkerSandbox,
                                            options: { snapshotTimeoutMs?: number } = {}) {
return function orchestrationLifecycle(pi: ExtensionAPI) {
  const snapshotBudgetMs = snapshotTimeoutMs(options.snapshotTimeoutMs);
  let launch: { digest: string; mode: string; cwd: string } | undefined;
  // A review preference can change the review question, never the delivery grant.
  type ReviewFocus = Record<PeerPlan["tool"], string>;
  let pendingFocus: (ReviewFocus & { cwd: string; digest: string }) | undefined;
  let planning = new Reassessment();
  let statusReady = false;
  let sourceOnlyRun = false;
  let pendingRestriction: {digest:string; cwd:string} | undefined;
  pi.events?.on("pico:source-only", value => {
    const data = value as Json;
    if (typeof data?.digest === "string" && typeof data.cwd === "string")
      pendingRestriction = {digest:data.digest, cwd:data.cwd};
  });
  let reviewFocus: ReviewFocus | undefined;
  pi.events?.on("pico:review-focus", value => {
    const data = value as Json;
    if (typeof data?.digest === "string" && typeof data.cwd === "string" &&
        typeof data.OpusReview === "string" && typeof data.GeminiReview === "string")
      pendingFocus = { cwd: data.cwd, digest: data.digest, OpusReview: data.OpusReview, GeminiReview: data.GeminiReview };
  });
  let delivering = false;
  let directRun: Json | undefined;
  let pendingDelivery: string | null = null;
  pi.events?.on("pico:direct", (value) => {
    const data = value as Json;
    if (typeof data?.digest === "string" && typeof data.cwd === "string" && typeof data.mode === "string" &&
        ["merge", "draft", "local"].includes(data.mode)) launch = { digest: data.digest, cwd: data.cwd, mode: data.mode };
  });
  let runId: string | null = null;
  let lastRunId: string | null = null;
  let lastTerminal: Json | null = null;
  let parentBlocked = false;
  let parentFailure: Json | null = null;
  const pendingReroutes = new Set<string>();
  const claudeCalls = new Map<string, { canonical: string; backend: string }>();
  // task_id -> the route approval for that task. Routing task B never touches task A.
  const approvals = new Map<string, RouteApproval>();
  // route_task toolCallId -> task id it routes, so a failed result clears only that task.
  const pendingRoutes = new Map<string, string>();
  // "<task_id>\0<step_id>" -> linked worktree a mutating worker is bound to for this run.
  const workspaces = new Map<string, string>();
  // Post-diff path-floor check state (#76), per task. Every worktree bound in the current route epoch (a rebind never
  // hides an earlier one); worktrees whose diff was underrated, re-checked after the re-route; tasks the parent record
  // says a mutating worker may have written for; the paths each task's checked worktree diffs changed (attribution of
  // the merged change at integrate_end); and the parent HEAD when the integrating wave began.
  const boundPaths = new Map<string, Set<string>>();
  const flooredPaths = new Map<string, Set<string>>();
  const recordBound = new Set<string>();
  const checkedChanges = new Map<string, Set<string>>();
  let integrationBase: string | null = null;
  let integrationPath: string | null = null;
  let integrationParentSnapshot: string | null = null;
  let integrationSnapshot: string | null = null;
  let integrationNeedsAbort = false;
  const floorRerouted = new Set<string>();
  const floorCompleted = new Map<string, Set<string>>();
  // Process lifetime: subagent id -> directory it was spawned in.
  const spawnedSubagents = new Map<string, string>();
  // Parent run: subagent id -> task/step it was spawned for.
  const subagentTasks = new Map<string, Attribution>();
  // toolCallId -> parent checkout snapshot taken before a worker call.
  const snapshots = new Map<string, CheckoutSnapshot>();
  // toolCallId -> worker call currently running.
  const inFlight = new Map<string, { taskId: string | null; stepId: string | null; tool: string; phase?: string }>();
  // toolCallId -> ClaudeWorker run the guard resolved; consumed by the tool's execute.
  const workerPlans = new Map<string, WorkerPlan>();
  const peerPlans = new Map<string, PeerPlan>();
  const trioMode = process.env.PICO_PROFILE === "trio";
  // The run's worker sandbox posture and repository allowlist, resolved and recorded at run start or resume.
  let workerSandbox: WorkerSandboxConfig | null = null;
  // Latched for the rest of the run once a worker call's parent-checkout check found drift or could not verify.
  let scopeLatch: { code: ScopeCode; detail: string } | null = null;
  // Phases already recorded blocked by a scope check, so a second check never restates a conflicting blocker.
  const scopeBlockedPhases = new Set<string>();
  let lastPhase = "routing";
  let currentTurn: number | null = null;
  const messageStarts = new Map<number, number>();
  // The explicitly declared wave: the only one under which tasks may run concurrently.
  let activeWave: { id: string; tasks: Map<string, string[]> } | null = null;
  // Implicit single-task waves (one per task) recorded in this process and not yet integrated. They never
  // allow concurrency; "auto" needs exactly one.
  const implicitOpen = new Map<string, string[]>();
  // Route epoch (escalations seen) of each task, and the epoch each implicit wave was recorded in.
  const routeEpochs = new Map<string, number>();
  const implicitEpoch = new Map<string, number>();
  // Workers (phase, step) whose start or terminal status this extension recorded.
  const autoWorkers = new Set<string>();
  let integrating: string | null = null;
  let batchStart = 0;
  let batchPeak = 0;
  let targetCwd: string | null = null;
  // Session scope: only subagents spawned during this parent run may be continued.
  const runSubagents = new Set<string>();
  const workerStarts = new Map<string, number>();
  let budget: BudgetState | null = null;
  let recordedPeak = 0;
  let compactionFailed = false;
  // Lead-call limit of the active run; null when none is configured (then nothing below applies).
  let leadStop: LeadStop | null = null;
  let leadLimit: { max: number; source: string; calls: number; warnAt: number | null; warned: boolean; reached: boolean } | null = null;
  // Set once the extension itself stopped the run at the limit (left IN_PROGRESS for a resume): every later tool call is refused.
  let limitStopped: string | null = null;
  // Retry budget for repeated failure signatures; resolved at run start (null before that and after the run).
  let failureBudget: { value: number; source: string } | null = null;
  let sessionId: string | null = null;
  let leaseTimer: ReturnType<typeof setInterval> | null = null;
  const leaseIdentity = leaseProcessState();
  // Time of the last successful lease grant or renewal, and the lease's expiry.
  let leaseRenewedAt = 0;
  let leaseTtlMs = DEFAULT_LEASE_TTL_MS;
  let lastCtx: ExtensionContext | null = null;
  // toolCallId -> abort handle of a ClaudeWorker run, so a lost lease stops it.
  const workerAborts = new Map<string, AbortController>();

  const owner = () => leaseOwner(sessionId, leaseIdentity.launcherOwner, process.pid, hostname(), leaseIdentity.nonce);
  const ownerArgs = () => ["--owner", owner()];
  const leaseArgs = () => [...ownerArgs(), "--pid", String(process.pid)];
  function stopHeartbeat(): void {
    if (leaseTimer) clearInterval(leaseTimer);
    leaseTimer = null;
  }
  function startHeartbeat(result: Json): void {
    stopHeartbeat();
    leaseGranted(result);
    leaseTimer = setInterval(() => { void renewLease(); }, LEASE_HEARTBEAT_MS);
    leaseTimer.unref?.();
  }
  function leaseGranted(result: Json): void {
    leaseRenewedAt = clock();
    const ttl = count((result.lease as Json | undefined)?.ttl_seconds);
    if (ttl) leaseTtlMs = ttl * 1000;
  }
  /** True once the lease may have expired without this process knowing: it must stop acting. */
  function leaseLapsed(): boolean {
    return runId !== null && clock() >= leaseRenewedAt + leaseTtlMs - Math.min(LEASE_SAFETY_MARGIN_MS, leaseTtlMs / 2);
  }
  /**
   * Leave the run to whoever owns it now: block every tool, abort work already
   * running under the lost lease, and never settle, finish or write to it.
   */
  function detach(result: Json): void {
    const id = runId;
    stopHeartbeat();
    runId = null;
    if (id) lastRunId = id;
    parentBlocked = true;
    parentFailure = result;
    blockAllWorktrees();
    for (const controller of workerAborts.values()) controller.abort();
    workerAborts.clear();
    if (inFlight.size > 0) lastCtx?.abort?.();
    resetRunState();
    diagnose("lease", result);
  }
  function selfExpire(cause: unknown = null): void {
    detach({ ok: false, error_code: "RUN_LEASE_SELF_EXPIRED", error_category: "LeaseNotRenewed",
      run_id: runId, cause });
  }
  /** Renew the run lease; detach when another owner holds it or renewals failed for too long. */
  async function renewLease(): Promise<void> {
    const id = runId;
    if (!id) { stopHeartbeat(); return; }
    const result = await command(LEASE, ["heartbeat", id, ...leaseArgs()]);
    if (runId !== id) return;
    if (result.ok !== false) { leaseGranted(result); return; }
    diagnose("lease_heartbeat", result);
    if (LEASE_LOST.has(String(result.error_code))) detach(result);
    else if (leaseLapsed()) selfExpire(result.error_code ?? result.error_category ?? null);
  }

  const workspaceKey = (taskId: string, stepId: string) => `${taskId}\u0000${stepId}`;
  const worktreeReady = () => !parentBlocked && [...approvals.values()].some((approval) => approval.worktreeReady);
  const anyClaudeBackend = () => [...approvals.values()].find((approval) => approval.claudeBackend)?.claudeBackend ?? null;
  const blockAllWorktrees = () => { for (const approval of approvals.values()) approval.worktreeReady = false; };

  function persist(active: boolean): void {
    if (sessionId && lastRunId && targetCwd) pi.appendEntry(SESSION_ENTRY,
      { run_id: lastRunId, session_id: sessionId, target_cwd: targetCwd, active, ...(sourceOnlyRun ? {sourceOnly:true} : {}), ...(active && planning.revision ? {assessment:planning.snapshot()} : {}) });
  }

  async function restore(ctx: ExtensionContext): Promise<void> {
    const manager = ctx.sessionManager;
    if (!manager) return;
    sessionId = manager.getSessionId();
    const entries = manager.getBranch();
    const marker = [...entries].reverse().find((entry) => entry.type === "custom" && entry.customType === SESSION_ENTRY);
    if (!marker || marker.type !== "custom") return;
    const data = marker.data as Json | undefined;
    if (!data || data.active !== true || data.session_id !== sessionId) return;
    if (typeof data.run_id !== "string" || typeof data.target_cwd !== "string") {
      parentBlocked = true;
      parentFailure = { ok: false, error_code: "PARENT_SESSION_MARKER_INVALID",
        error_category: "InvalidSessionEntry" };
      return;
    }
    if (!samePath(data.target_cwd, ctx.cwd)) {
      lastRunId = data.run_id;
      parentBlocked = true;
      parentFailure = { ok: false, error_code: "SESSION_REPOSITORY_MISMATCH",
        error_category: "TargetWorktreeChanged", run_id: data.run_id };
      return;
    }
    targetCwd = ctx.cwd;
    // Resume = verify identity, take the single-owner run lease, verify the
    // resume checkpoint. A held or stale lease and checkpoint drift fail closed.
    const args = ["resume", data.run_id, "--worktree", ctx.cwd];
    if (process.env.PI_TARGET_REPOSITORY) args.push("--repo", process.env.PI_TARGET_REPOSITORY);
    args.push(...leaseArgs());
    // A launcher-held lease moves to this process only through the explicit hand-off.
    if (leaseIdentity.launcherOwner) args.push("--handoff");
    const result = await command(PARENT, args);
    if (result.status !== "IN_PROGRESS" || result.run_id !== data.run_id) {
      if (result.ok === false) { parentBlocked = true; parentFailure = result; lastRunId = data.run_id; }
      else { lastRunId = data.run_id; lastTerminal = result; persist(false); }
      return;
    }
    runId = data.run_id;
    lastRunId = runId;
    targetCwd = ctx.cwd;
    parentBlocked = false;
    parentFailure = null;
    // Runtime permissions, waves, and worker handles are deliberately not restored.
    resetRunState();
    sourceOnlyRun = data.sourceOnly === true;
    if (data.assessment && !planning.restore(data.assessment)) {
      ctx.ui.notify("Invalid assessment checkpoint. Reconstruct from primary evidence.", "warning");
    }
    directRun = result.delivery as Json | undefined;
    for (const phase of Array.isArray(result.reroute_phases) ? result.reroute_phases : []) {
      if (typeof phase === "string") pendingReroutes.add(phase);
    }
    // A scope check latched before the stop stays latched: resuming never re-enables workers or COMPLETED.
    if (result.scope_latch === SCOPE_VIOLATION || result.scope_latch === SCOPE_UNVERIFIABLE) {
      scopeLatch = { code: result.scope_latch, detail: "recorded in this run before it was resumed" };
    }
    for (const phase of Array.isArray(result.path_floor_phases) ? result.path_floor_phases : []) {
      if (typeof phase === "string") floorRerouted.add(phase);
    }
    // Bound worktrees are not restored: such a task's diff is unverifiable until its worktree is bound again.
    for (const phase of Array.isArray(result.bound_phases) ? result.bound_phases : []) {
      if (typeof phase === "string") recordBound.add(phase);
    }
    budget = initialBudgetState();
    startHeartbeat(result);
    // A resumed run is bound by the effective limit too, counting from the calls already made.
    await configureLeadLimit();
    await configureFailureBudget();
    await configureWorkerSandbox();
  }

  function diagnose(operation: string, result: Json): void {
    const diagnostic = { component: result.component ?? "parent_orchestration",
      operation, run_id: result.run_id ?? runId, event_kind: result.event_kind ?? null,
      lifecycle_state: result.lifecycle_state ?? (parentBlocked ? "BLOCKED" : "IN_PROGRESS"),
      error_code: result.error_code ?? result.blocker_code ?? "PARENT_OPERATION_FAILED",
      error_category: result.error_category ?? "OperationRejected",
      error: result.error ?? null, validation_path: result.validation_path ?? null,
      orchestrator_commit: result.orchestrator_commit ?? null,
      orchestrator_root: ROOT, resource_path: result.resource_path ?? PARENT };
    process.stderr.write(`[orchestration-lifecycle] ${JSON.stringify(diagnostic)}\n`);
  }

  async function event(data: Json): Promise<boolean> {
    const id = runId;
    if (!id) return false;
    const result = await command(PARENT, ["event", id, ...ownerArgs()], data);
    if (runId !== id) return false;
    if (result.ok === false) {
      if (LEASE_LOST.has(String(result.error_code))) { detach(result); return false; }
      diagnose("event", result); parentFailure = result;
      parentBlocked = true; blockAllWorktrees(); return false;
    }
    return true;
  }
  /** Like event(), but a refusal whose code is in `soft` is returned to the caller and never blocks the run. */
  async function eventUnlessRefused(data: Json, soft: ReadonlySet<string>): Promise<Json> {
    if (!runId) return { ok: false };
    const result = await command(PARENT, ["event", runId, ...ownerArgs()], data);
    if (result.ok === false) {
      if (soft.has(String(result.error_code))) { diagnose("event", result); return result; }
      if (LEASE_LOST.has(String(result.error_code))) { detach(result); return result; }
      diagnose("event", result); parentFailure = result;
      parentBlocked = true; blockAllWorktrees();
    }
    return result;
  }
  /** Telemetry failures are advisory. A definitive loss of ownership applies to every tool. */
  async function observe(data: Json): Promise<boolean> {
    const id = runId;
    if (!id) return false;
    const result = await command(PARENT, ["event", id, ...ownerArgs()], data);
    if (id !== runId) return false;
    if (result.ok !== false) return true;
    if (LEASE_LOST.has(String(result.error_code))) detach(result);
    else diagnose("telemetry", result);
    return false;
  }
  function resetRunState(): void {
    directRun = undefined;
    planning = new Reassessment();
    statusReady = false;
    sourceOnlyRun = false;
    reviewFocus = undefined;
    pendingDelivery = null;
    runSubagents.clear(); workerStarts.clear(); recordedPeak = 0;
    approvals.clear(); pendingRoutes.clear(); workspaces.clear(); snapshots.clear();
    subagentTasks.clear(); inFlight.clear(); claudeCalls.clear(); workerPlans.clear(); peerPlans.clear();
    scopeLatch = null; scopeBlockedPhases.clear(); activeWave = null; integrating = null; implicitOpen.clear(); routeEpochs.clear(); implicitEpoch.clear(); autoWorkers.clear(); lastPhase = "routing";
    currentTurn = null; messageStarts.clear(); leadLimit = null; leadStop = null; failureBudget = null; workerSandbox = null;
    batchStart = 0; batchPeak = 0;
    pendingReroutes.clear();
    boundPaths.clear(); flooredPaths.clear(); recordBound.clear(); checkedChanges.clear(); integrationBase = null; integrationPath = null; integrationParentSnapshot = null; integrationSnapshot = null; integrationNeedsAbort = false; floorRerouted.clear(); floorCompleted.clear();
  }
  /**
   * Resolve this run's lead-call limit and warning threshold (explicit env from the launcher, else the repository
   * policy) and record them. An invalid value blocks the run closed: a limit that cannot be honored is never
   * silently dropped.
   */
  async function configureLeadLimit(): Promise<void> {
    leadLimit = null;
    if (!runId) return;
    const invalid = (code: string) => {
      parentBlocked = true; blockAllWorktrees();
      parentFailure = { ok: false, error_code: code, error_category: "InvalidLeadCallLimit" };
      diagnose("lead_limit", parentFailure);
    };
    let max: number | null = null;
    let source = "policy";
    let warnAt: number | null = null;
    const raw = process.env[LEAD_LIMIT_ENV];
    const rawWarn = process.env[LEAD_WARN_ENV];
    const positive = /^[1-9][0-9]{0,8}$/;
    if (raw !== undefined && raw !== "") {
      if (!positive.test(raw)) return invalid("MAX_LEAD_CALLS_INVALID");
      max = Number(raw);
      const named = process.env[LEAD_LIMIT_SOURCE_ENV];
      source = named !== undefined && LEAD_LIMIT_SOURCES.has(named) ? named : "env";
      if (rawWarn !== undefined && rawWarn !== "") {
        if (!positive.test(rawWarn)) return invalid("LEAD_CALLS_WARN_AT_INVALID");
        warnAt = Number(rawWarn);
      }
    }
    if (max === null || warnAt === null) {
      const limits = await command(AUTONOMY, ["limits", "--worktree", targetCwd ?? "."]);
      if (limits.ok !== false) {
        if (max === null) max = count(limits.max_lead_calls) || null;
        // The repository's threshold applies only below the effective limit; otherwise the 80% default does.
        const inherited = count(limits.lead_calls_warn_at);
        if (warnAt === null && max !== null && inherited !== null && inherited >= 1 && inherited < max) warnAt = inherited;
      }
    }
    if (max === null) return;
    if (warnAt !== null && warnAt >= max) return invalid("LEAD_CALLS_WARN_AT_INVALID");
    // Default: 80% of the limit, rounded down; no warning when that is below the first call.
    if (warnAt === null) { const derived = Math.floor(max * 0.8); warnAt = derived >= 1 && derived < max ? derived : null; }
    const result = await command(PARENT, ["event", runId, ...ownerArgs()],
      { kind: "lead_limit", state: "set", max_lead_calls: max, source, ...(warnAt === null ? {} : { warn_at: warnAt }) });
    if (result.ok === false) {
      if (LEASE_LOST.has(String(result.error_code))) detach(result);
      else { diagnose("lead_limit", result); parentFailure = result; parentBlocked = true; blockAllWorktrees(); }
      return;
    }
    // A resumed run keeps counting from the calls already recorded; the count never resets.
    // The count is the larger of the recorded telemetry and the extension's own earlier count.
    const recorded = result.context as Json | undefined;
    const telemetry = Array.isArray(recorded?.lead_calls) ? (recorded!.lead_calls as unknown[]).length : 0;
    const own = count((recorded?.lead_call_limit as Json | undefined)?.calls_seen) ?? 0;
    leadLimit = { max, source, calls: Math.max(telemetry, own), warnAt, warned: false, reached: false };
    await crossThresholds();
  }
  /**
   * Resolve the per-signature retry budget (launcher environment, else the repository policy, else the default).
   * An invalid value blocks the run closed rather than being dropped.
   */
  async function configureFailureBudget(): Promise<void> {
    failureBudget = null;
    if (!runId) return;
    const invalid = () => {
      parentBlocked = true; blockAllWorktrees();
      parentFailure = { ok: false, error_code: "FAILURE_RETRY_BUDGET_INVALID", error_category: "InvalidFailureRetryBudget" };
      diagnose("failure_retry_budget", parentFailure);
    };
    const raw = process.env[FAILURE_BUDGET_ENV];
    if (raw !== undefined && raw !== "") {
      if (!/^(0|[1-9][0-9]{0,3})$/.test(raw)) return invalid();
      const named = process.env[FAILURE_BUDGET_SOURCE_ENV];
      failureBudget = { value: Number(raw), source: named !== undefined && FAILURE_BUDGET_SOURCES.has(named) ? named : "env" };
      return;
    }
    const limits = await command(AUTONOMY, ["limits", "--worktree", targetCwd ?? "."]);
    const configured = limits.ok === false ? null : limits.failure_retry_budget;
    if (configured !== undefined && configured !== null) {
      if (typeof configured !== "number" || !Number.isInteger(configured) || configured < 0 || configured > 1000) return invalid();
      failureBudget = { value: configured, source: "policy" };
      return;
    }
    failureBudget = { value: DEFAULT_FAILURE_RETRY_BUDGET, source: "default" };
  }
  /**
   * Resolve the run's worker sandbox (#63) and record it on the run: on by default, `opted_out` only through an
   * explicit PI_ORCHESTRATOR_WORKER_SANDBOX=0, plus the opt-in network allowlist and cache directories from
   * `worker_sandbox` in `.pi/autonomy.yaml` on the repository's DEFAULT branch on GitHub (tools/worker_sandbox_policy.py,
   * read like publication permissions). The checkout's working tree is never authority: worker commits are
   * integrated into it. A failed or invalid read widens nothing. The recorder pins the widening at run start and
   * returns what workers may use; a resume can narrow it, never widen it (the refused part is recorded). When the
   * record cannot be written, nothing is widened. An invalid PI_ORCHESTRATOR_WORKER_SANDBOX value records nothing;
   * each ClaudeWorker call then fails WORKER_CONFIG_INVALID.
   */
  async function configureWorkerSandbox(): Promise<void> {
    workerSandbox = null;
    const id = runId;
    if (!id) return;
    const repo = process.env.PI_TARGET_REPOSITORY;
    const verdict = await command(WORKER_SANDBOX_POLICY, ["--worktree", targetCwd ?? ".", ...(repo ? ["--repo", repo] : [])]);
    if (runId !== id) return;
    const declared = verdict.ok === false ? null : verdict.worker_sandbox;
    const policy = declared && typeof declared === "object" && !Array.isArray(declared) ? declared as Json : null;
    const sources = new Set(["default_branch", "default", "unavailable", "invalid"]);
    let policySource = verdict.ok !== false && typeof verdict.policy_source === "string" && sources.has(verdict.policy_source)
      ? verdict.policy_source : "unavailable";
    let requested: WorkerSandboxConfig;
    try {
      try {
        requested = workerSandboxConfig(policySource === "default_branch" ? policy : null);
      } catch (error) {
        if (!(error instanceof WorkerConfigError) || policy === null) throw error;
        policySource = "invalid";
        requested = workerSandboxConfig(null);
      }
    } catch (error) {
      if (!(error instanceof WorkerConfigError)) throw error;
      diagnose("worker_sandbox", { ok: false, error_code: "WORKER_CONFIG_INVALID", error_category: "InvalidWorkerSandbox",
        error: error.message });
      return;
    }
    const commit = typeof verdict.policy_commit === "string" && /^[0-9a-f]{40,64}$/.test(verdict.policy_commit)
      ? verdict.policy_commit : null;
    const userKeys = Array.isArray(verdict.user_settings_widening)
      ? verdict.user_settings_widening.filter((key): key is string => typeof key === "string") : [];
    const recorded = await command(PARENT, ["event", runId, ...ownerArgs()], { kind: "worker_sandbox",
      state: requested.state, source: requested.source, allowed_domains: requested.allowedDomains,
      cache_directories: requested.cacheDirectories, policy_source: policySource, policy_commit: commit,
      local_drift: verdict.local_drift === true, user_settings_widening: userKeys });
    if (runId !== id) return;
    if (recorded.ok === false && LEASE_LOST.has(String(recorded.error_code))) return detach(recorded);
    if (recorded.ok === false) diagnose("worker_sandbox", recorded);
    // Only what the recorder kept (the run-start pin, or less) is used; without that answer nothing is widened.
    const effective = recorded.ok === false ? null : recorded.worker_sandbox_effective as Json | undefined;
    const keep = (value: unknown, wanted: string[]) => Array.isArray(value)
      ? wanted.filter((item) => (value as unknown[]).includes(item)) : [];
    workerSandbox = { ...requested, allowedDomains: keep(effective?.allowed_domains, requested.allowedDomains),
      cacheDirectories: keep(effective?.cache_directories, requested.cacheDirectories) };
  }
  /**
   * The HEAD a step's state is measured at: its own bound worktree; for an unbound step (a read-only reviewer) the
   * task's bound mutating worktree, where the task's real commits land; the target checkout only when the task has
   * none. Null when it cannot be resolved: the recorder then treats the state as unchanged.
   */
  async function headOf(taskId: string, stepId: string): Promise<string | null> {
    const own = workspaces.get(workspaceKey(taskId, stepId));
    const prefix = `${taskId}\u0000`;
    const taskBound = [...workspaces].find(([key]) => key.startsWith(prefix))?.[1];
    const path = own ?? taskBound ?? targetCwd;
    if (!path) return null;
    const result = await command(SESSION_SCOPE, [], { operation: "head", path });
    if (result.ok === true && typeof result.head === "string" && /^[0-9a-f]{40,64}$/.test(result.head)) return result.head;
    diagnose("failure_head", { ok: false, error_code: "FAILURE_HEAD_UNKNOWN", error_category: "HeadUnresolved", run_id: runId });
    return null;
  }
  /** Digest of the declared inputs' status, set by the launcher; null when the run has none. */
  function inputsDigest(): string | null {
    const value = process.env[INPUTS_DIGEST_ENV];
    return value !== undefined && /^[0-9a-f]{64}$/.test(value) ? value : null;
  }
  /**
   * The retry gate: before a routed worker starts, ask the record whether this step's current failure signature
   * (same HEAD and inputs) has used up the retry budget. A refusal blocks only this call: the step is recorded
   * blocked, the run and the other tasks continue. A gate that cannot be evaluated is diagnosed and lets the
   * call through (it only guards against wasted work, never against an unsafe action).
   */
  async function retryGate(taskId: string, phase: string, stepId: string): Promise<string | undefined> {
    if (!runId || !failureBudget) return undefined;
    const id = runId;
    const head = await headOf(taskId, stepId);
    if (id !== runId) return undefined; // The dispatch guard refuses a changed run.
    const digest = inputsDigest();
    const result = await command(PARENT, ["event", runId, ...ownerArgs()],
      { kind: "retry_gate", phase, step_id: stepId, retry_budget: failureBudget.value, source: failureBudget.source,
        ...(head ? { head } : {}), ...(digest ? { inputs_digest: digest } : {}) });
    if (id !== runId) return undefined;
    if (result.ok === false) {
      if (LEASE_LOST.has(String(result.error_code))) detach(result);
      else diagnose("retry_gate", result);
      return undefined;
    }
    const gate = result.retry_gate as Json | undefined;
    if (gate?.refused !== true) return undefined;
    if (gate.code === "PREREQUISITE_UNCHANGED") {
      return `PREREQUISITE_UNCHANGED: step ${stepId} of task ${taskId} is blocked by the unresolved prerequisite ${String(gate.failure_code)} ` +
        `and neither the commit nor the declared inputs changed since. It is recorded blocked, not retried. Resolve the prerequisite ` +
        `(a new commit or changed inputs) or leave the task PARTIAL or BLOCKED; other tasks may continue.`;
    }
    return `REPEATED_INEFFECTIVE_ACTION: step ${stepId} of task ${taskId} failed ${String(gate.count)} times with ${String(gate.failure_code)} ` +
      `at the same commit and inputs (retry budget ${String(gate.retry_budget)}; signature ${String(gate.signature).slice(0, 12)}). ` +
      `The step is recorded blocked. Change something first (a new commit, different inputs, or escalate the route) or leave the task PARTIAL or BLOCKED; other tasks may continue.`;
  }
  /** The structured failure code a worker result carries (its own blocker_code), else WORKER_FAILED. */
  function failureCode(details: Json): string {
    return typeof details.blocker_code === "string" && FAILURE_CODE.test(details.blocker_code) ? details.blocker_code : "WORKER_FAILED";
  }
  /**
   * Record a failed worker (not an abort) as a failure signature, or a result that declares its own
   * blocker_kind: "prerequisite". Only structured fields are read; the record classifies the code
   * (tools/parent_orchestration.py is_prerequisite). Free text is never parsed.
   */
  async function recordWorkerFailure(worker: { taskId: string | null; stepId: string | null; phase?: string },
                                     isError: boolean, details: Json, code: string): Promise<void> {
    if (!runId || !worker.taskId || !worker.stepId || !worker.phase) return;
    const declared = details.blocker_kind === "prerequisite";
    if (isError ? details.error === "ABORTED" : !(declared && typeof details.blocker_code === "string")) return;
    const head = await headOf(worker.taskId, worker.stepId);
    const digest = inputsDigest();
    await observe({ kind: "failure", phase: worker.phase, step_id: worker.stepId, code,
      ...(declared ? { blocker_kind: "prerequisite" } : {}),
      ...(head ? { head } : {}), ...(digest ? { inputs_digest: digest } : {}) });
  }
  /** Warn once at the warning threshold; at the limit, restrict tools to status and finish. */
  async function crossThresholds(): Promise<void> {
    const used = leadLimit;
    if (!used) return;
    if (used.warnAt !== null && used.calls >= used.warnAt && !used.warned) {
      used.warned = true;
      await observe({ kind: "lead_call_warning", calls: used.calls });
      if (used !== leadLimit) return;
      pi.sendMessage?.({ customType: "lead-call-warning", display: true,
        content: `LEAD_CALL_WARNING: ${used.calls} of ${used.max} lead calls are used. Converge now: wrap up the current work, integrate finished tasks and record outcomes. ` +
          `At ${used.max} calls only orchestration_record status or finish stays available.` }, { deliverAs: "steer" });
    }
    if (used.calls >= used.max && !used.reached) {
      used.reached = true;
      await observe({ kind: "lead_limit", state: "reached", calls: used.calls });
    }
  }
  const leadGraceLeft = () => leadLimit ? Math.max(0, leadLimit.max + LEAD_CALL_GRACE - leadLimit.calls) : 0;
  /** The lead has used its calls; it may still read status and finish. */
  function leadLimitBlock(): string {
    const used = leadLimit!;
    return `LEAD_CALL_LIMIT: ${used.calls} of ${used.max} lead calls are used. Only orchestration_record status or finish is available now. ` +
      `Call orchestration_record {"action":"finish"} immediately with an explicit outcome (COMPLETED, PARTIAL, BLOCKED or FAILED); ` +
      `${leadGraceLeft()} more model call(s) are allowed before the run is stopped for an operator to resume with a higher limit.`;
  }
  /**
   * The lead did not finish within the grace. Fail closed but resumable: record the stop (the recorder writes a fresh
   * resume checkpoint and keeps the run IN_PROGRESS, stopped_reason LEAD_CALL_LIMIT), account for workers still in
   * flight, release the lease through the owner path, then stop the agent. The run is NOT finished.
   */
  async function stopAtLeadLimit(): Promise<void> {
    const id = runId;
    if (!id || !leadLimit) return;
    const used = leadLimit;
    for (const worker of inFlight.values()) {
      if (worker.taskId && worker.stepId) await observe({ kind: "worker", phase: worker.phase ?? worker.taskId,
        step_id: worker.stepId, status: "blocked", blocker_code: "LEAD_CALL_LIMIT", only_if_open: true });
      if (runId !== id) return;
    }
    for (const controller of workerAborts.values()) controller.abort();
    // Let aborted workers settle (bounded) before the checkpoint is taken and the lease is released, so no
    // worktree changes afterwards without anyone holding the lease.
    const settleBy = Date.now() + LEAD_STOP_SETTLE_MS;
    while (workerAborts.size > 0 && Date.now() < settleBy) await new Promise((resolve) => setTimeout(resolve, 25));
    if (runId !== id) return;
    workerAborts.clear();
    inFlight.clear();
    const stopped = await command(PARENT, ["event", id, ...ownerArgs()], { kind: "lead_call_limit_reached", calls: used.calls });
    if (runId !== id) return;
    if (stopped.ok === false) {
      // No fresh checkpoint: the run cannot be left resumable. Stay closed; the normal settle path ends it.
      if (LEASE_LOST.has(String(stopped.error_code))) { detach(stopped); return; }
      diagnose("lead_limit_stop", stopped);
      parentFailure = stopped; parentBlocked = true; blockAllWorktrees();
      lastCtx?.abort?.();
      return;
    }
    stopHeartbeat();
    const released = await command(LEASE, ["release", id, ...ownerArgs()]);
    if (released.ok === false) diagnose("lead_limit_release", released);
    runId = null;
    lastRunId = id;
    blockAllWorktrees();
    limitStopped = `LEAD_CALL_LIMIT: the run was stopped after ${used.calls} lead calls (limit ${used.max}) and left in progress for an operator to resume with a higher limit; nothing more can be recorded or run`;
    lastCtx?.abort?.();
  }
  async function scopeCheck(target: string, worker: string): Promise<Json> {
    const scope = await command(SESSION_SCOPE, [], { target_cwd: target, worker_cwd: worker });
    // Outside any Git repository, only the session's own directory is in scope.
    if (scope.ok !== true && scope.blocker_code === "SESSION_TARGET_UNRESOLVED" && samePath(target, worker)) {
      return { ok: true };
    }
    return scope;
  }
  /**
   * Snapshot the parent checkout inside the snapshot budget. Success needs a complete digest from the helper; anything
   * else -- no target, a helper timeout, spawn failure, nonzero exit, malformed output, or the helper's own typed
   * failure -- is a SnapshotFailure with metadata only. A failure is never a digest and never a "change".
   */
  async function snapshot(path = targetCwd): Promise<SnapshotOutcome> {
    const started = performance.now();
    const deadline = snapshotHelperDeadlineMs(snapshotBudgetMs);
    const fail = (fields: Partial<SnapshotFailure>): SnapshotOutcome => ({ ok: false, failure: {
      operation: "snapshot", suboperation: null, error_kind: "Unknown", exit_code: null, signal: null, errno: null,
      helper_elapsed_ms: null, ...fields, elapsed_ms: Math.round(performance.now() - started),
      deadline_ms: deadline, timeout_ms: snapshotBudgetMs } });
    if (!path) return fail({ suboperation: "target", error_kind: "TargetUnresolved" });
    const result = await command(SESSION_SCOPE, [], { operation: "snapshot", path, deadline_ms: deadline },
      snapshotBudgetMs);
    const number = (value: unknown) => typeof value === "number" && Number.isFinite(value) ? value : null;
    const token = (value: unknown) => typeof value === "string" && /^[A-Za-z0-9_.-]{1,64}$/.test(value) ? value : null;
    if (result.ok === true) {
      if (typeof result.digest === "string" && /^[0-9a-f]{64}$/.test(result.digest) && Array.isArray(result.status)
          && result.status.every((entry) => typeof entry === "string")) {
        return { ok: true, elapsedMs: Math.round(performance.now() - started), snapshot: { digest: result.digest,
          status: result.status as string[], statusCount: number(result.status_count) ?? result.status.length } };
      }
      return fail({ suboperation: "result", error_kind: "MalformedOutput" });
    }
    if (result.component === "orchestration_subprocess") {
      // The helper itself did not answer: runJson's timeout, spawn failure, nonzero exit or malformed output.
      return fail({ suboperation: "subprocess", error_kind: token(result.error_category) ?? "Unknown",
        exit_code: number(result.exit_code), signal: token(result.signal) ?? number(result.signal),
        errno: token(result.errno) });
    }
    return fail({ suboperation: token(result.suboperation), error_kind: token(result.error_kind) ?? token(result.blocker_code) ?? "Unknown",
      exit_code: number(result.exit_code), signal: number(result.signal), errno: number(result.errno),
      helper_elapsed_ms: number(result.elapsed_ms) });
  }
  function describeFailure(failure: SnapshotFailure): string {
    return `${failure.operation}/${failure.suboperation ?? "unknown"} ${failure.error_kind}` +
      (failure.exit_code !== null ? ` exit ${failure.exit_code}` : "") + (failure.signal !== null ? ` signal ${failure.signal}` : "") +
      ` after ${failure.elapsed_ms} ms (snapshot budget ${failure.timeout_ms} ms, helper deadline ${failure.deadline_ms} ms)`;
  }
  function diagnoseScope(data: Json): void {
    process.stderr.write(`[orchestration-lifecycle] ${JSON.stringify({ component: "worker_scope", run_id: runId, ...data })}\n`);
  }
  /** A scope check's closed record fields: verdict, stage, digests, counts and failure metadata. */
  function scopeRecord(verdict: "drift" | "unverifiable", stage: "before" | "after", latched: boolean,
                       worker: { taskId: string | null; stepId: string | null; tool: string } | null,
                       before: CheckoutSnapshot | null, after: SnapshotOutcome | null): Json {
    const failure = after && !after.ok ? after.failure : null;
    const changed = before && after?.ok ? after.snapshot.status.filter((entry) => !before.status.includes(entry)).length : null;
    return { kind: "scope_check", stage, verdict, latched,
      phase: (worker?.taskId && approvals.get(worker.taskId)?.phase) || lastPhase,
      task_id: worker?.taskId ?? null, step_id: worker?.stepId ?? null, tool: worker?.tool ?? null,
      before_digest: before?.digest ?? null, after_digest: after?.ok ? after.snapshot.digest : null,
      changed_count: changed,
      operation: failure?.operation ?? "snapshot", suboperation: failure?.suboperation ?? null,
      error_kind: failure?.error_kind ?? null, exit_code: failure?.exit_code ?? null,
      signal: failure?.signal === null || failure?.signal === undefined ? null : String(failure.signal),
      elapsed_ms: failure ? failure.elapsed_ms : after?.ok ? after.elapsedMs : null,
      deadline_ms: snapshotHelperDeadlineMs(snapshotBudgetMs), timeout_ms: snapshotBudgetMs };
  }
  /**
   * Compare the parent checkout after a worker call with its snapshot from before the call. A differing complete
   * digest is drift (WORKER_SCOPE_VIOLATION): the checkout changed while the call was in flight, by whom is not
   * established. A failed after-snapshot is WORKER_SCOPE_UNVERIFIABLE: nothing is claimed about a change. Both latch
   * for the rest of the run; a later successful snapshot never clears the latch. Returns the blocker text, or null.
   */
  async function verifyAfterWorker(worker: { taskId: string | null; stepId: string | null; tool: string } | null,
                                   before: CheckoutSnapshot): Promise<string | null> {
    const after = await snapshot();
    if (after.ok && after.snapshot.digest === before.digest) return null;
    const code: ScopeCode = after.ok ? SCOPE_VIOLATION : SCOPE_UNVERIFIABLE;
    const record = scopeRecord(after.ok ? "drift" : "unverifiable", "after", true, worker, before, after);
    let detail: string;
    if (after.ok) {
      const changed = after.snapshot.status.filter((entry) => !before.status.includes(entry));
      detail = changed.length > 0 ? changed.slice(0, 5).join(", ") + (changed.length > 5 ? `, +${changed.length - 5} more` : "")
        : "status entries unchanged; staged, unstaged, untracked or HEAD state differs";
    } else {
      detail = describeFailure(after.failure);
    }
    diagnoseScope({ ...record, blocker_code: code });
    if (!scopeLatch) scopeLatch = { code, detail };
    blockAllWorktrees();
    await event(record);
    const phase = String(record.phase);
    if (!scopeBlockedPhases.has(phase)) {
      scopeBlockedPhases.add(phase);
      await event({ kind: "phase", phase, status: "blocked", blocker_code: code });
    }
    return code === SCOPE_VIOLATION
      ? `Orchestration blocker: ${SCOPE_VIOLATION}. The parent checkout changed while this worker call was in flight (${detail}). ` +
        "Which process changed it (this worker, the lead, or anything else writing to the checkout) is not established. " +
        "Workers may only write in their bound worktree. Nothing was reverted; inspect the parent checkout. " +
        "No further workers, integration or COMPLETED finish in this run: finish PARTIAL or BLOCKED."
      : `Orchestration blocker: ${SCOPE_UNVERIFIABLE}. The parent checkout could not be verified after this worker call (${detail}). ` +
        "No change is claimed; the checkout is simply unverified. Nothing was reverted; inspect the parent checkout. " +
        `No further workers, integration or COMPLETED finish in this run: finish PARTIAL or BLOCKED. If the checkout is slow, raise ${SNAPSHOT_TIMEOUT_ENV} for the next run.`;
  }
  function scopeLatchReason(): string {
    const latch = scopeLatch!;
    return latch.code === SCOPE_VIOLATION
      ? `${SCOPE_VIOLATION}: the parent checkout changed while a worker call was in flight (${latch.detail}); the cause is not established. Inspect the parent checkout; this run refuses further workers, integration and a COMPLETED finish (finish PARTIAL or BLOCKED)`
      : `${SCOPE_UNVERIFIABLE}: the parent checkout could not be verified after a worker call (${latch.detail}). This run refuses further workers, integration and a COMPLETED finish (finish PARTIAL or BLOCKED)`;
  }

  /**
   * Resolve the routed task and step a worker call belongs to. An explicit
   * attribution (label or prompt tag) is required once more than one task is
   * routed; with exactly one approval an untagged call resolves to it as long
   * as its step is unambiguous for the tool's family.
   */
  type Resolution = { approval: RouteApproval | null; step: StepApproval | null } | { block: string };
  function resolveWorker(toolName: string, input: Record<string, unknown>): Resolution {
    if (toolName === "message_subagent") {
      // A continuation keeps the spawn's model and thinking; attribute it for wave accounting only.
      const tag = typeof input.subagent_id === "string" ? subagentTasks.get(input.subagent_id) : undefined;
      const approval = tag ? approvals.get(tag.taskId) ?? null
        : approvals.size === 1 ? [...approvals.values()][0] : null;
      return { approval, step: tag && approval ? approval.steps.get(tag.stepId) ?? null : null };
    }
    const family = isPeer(toolName) ? PEERS.get(toolName) : CLAUDE_TOOLS.has(toolName) ? "claude" : "codex";
    const tag = workerAttribution(toolName, input);
    if (!tag && (isPeer(toolName) || trioMode))
      return { block: "WORKER_TASK_UNATTRIBUTED: name the routed task and step explicitly" };
    const convention = CLAUDE_TOOLS.has(toolName) ? "start the prompt with [pico-task <task_id>:<step_id>]"
      : "pass label \"<task_id>:<step_id>\"";
    // ClaudeWorker has no implicit single-task fallback: it always names its step.
    if (!tag && toolName === "ClaudeWorker") return { block: `WORKER_TASK_UNATTRIBUTED: ClaudeWorker prompts ${convention}` };
    if (tag) {
      const approval = approvals.get(tag.taskId);
      if (!approval) return { block: `WORKER_TASK_UNROUTED: task ${tag.taskId} has no successful route_task approval in this run` };
      const step = approval.steps.get(tag.stepId);
      if (!step) return { block: `WORKER_STEP_UNKNOWN: the routed plan of task ${tag.taskId} has no step ${tag.stepId}` };
      if (step.family !== family) {
        return { block: `MODEL_BACKEND_MISMATCH: step ${tag.stepId} of task ${tag.taskId} is a ${step.family} step` };
      }
      return { approval, step };
    }
    if (approvals.size === 0) return { approval: null, step: null };
    if (approvals.size > 1) {
      return { block: `WORKER_TASK_UNATTRIBUTED: several tasks are routed; ${convention} so the worker resolves to its task's approval` };
    }
    const approval = [...approvals.values()][0];
    const candidates = [...approval.steps.values()].filter((step) => step.family === family);
    if (candidates.length === 0) {
      return { block: `MODEL_BACKEND_MISMATCH: the routed plan of task ${approval.taskId} has no ${family} step` };
    }
    const [first] = candidates;
    if (candidates.every((step) => step.model === first.model && step.effort === first.effort && step.mode === first.mode)) {
      return { approval, step: first };
    }
    return { block: `WORKER_STEP_UNATTRIBUTED: task ${approval.taskId} has several ${family} steps with different assignments; ${convention}` };
  }

  /**
   * Always-on session isolation, also between parent runs: a follow-up turn
   * after /orchestrate must not resume a shared Claude session, hand Claude the
   * Pi conversation, or continue a subagent from another repository.
   */
  async function guardOutsideRun(call: { toolName: string; input: Record<string, unknown> }, cwd: string): Promise<Guard> {
    if (isPeer(call.toolName)) return { block: true, reason: "WORKER_TASK_UNROUTED: review needs an active trio run" };
    if (call.toolName === "ClaudeWorker") {
      return { block: true, reason: "WORKER_TASK_UNROUTED: ClaudeWorker runs only for a routed Claude step of an active /orchestrate run" };
    }
    if (call.toolName === "AskClaude") {
      if (call.input.isolated === false) {
        return { block: true, reason: "SESSION_ISOLATION_REQUIRED: AskClaude runs isolated while the orchestrator is loaded; pass state through explicit artifacts" };
      }
      const scope = await scopeCheck(cwd, process.cwd());
      if (scope.ok !== true) {
        return { block: true, reason: `${String(scope.blocker_code ?? "SESSION_REPOSITORY_MISMATCH")}: the Claude worker directory is outside this session's repository` };
      }
      call.input.isolated = true;
    }
    if (call.toolName === "message_subagent") {
      const id = call.input.subagent_id;
      const origin = typeof id === "string" ? spawnedSubagents.get(id) : undefined;
      if (!origin) {
        return { block: true, reason: "SESSION_SCOPE_UNVERIFIED: this subagent was not spawned in the current Pi process; spawn a fresh worker and pass state through explicit artifacts" };
      }
      const scope = await scopeCheck(cwd, origin);
      if (scope.ok !== true) {
        return { block: true, reason: "SESSION_REPOSITORY_MISMATCH: this subagent was spawned in another repository" };
      }
    }
    return undefined;
  }
  async function settle(): Promise<void> {
    const id = runId;
    if (!id) return;
    const stop = leadStop ? ["--stop-cause", leadStop.cause, ...(leadStop.retryAfter ? ["--retry-after", leadStop.retryAfter] : [])] : [];
    const result = await command(PARENT, ["settle", id, ...ownerArgs(), ...stop]);
    if (runId !== id) return;
    if (result.ok === false) {
      if (LEASE_LOST.has(String(result.error_code))) return detach(result);
      diagnose("settle", result);
      parentBlocked = true;
      parentFailure = result;
      return;
    }
    lastTerminal = result;
    persist(false);
    runId = null;
    stopHeartbeat();
    parentBlocked = false;
    parentFailure = null;
    budget = null;
    compactionFailed = false;
    resetRunState();
  }

  /** Close the concurrency accounting of a worker; emits telemetry when the last one in flight returns. */
  async function workerFinished(toolCallId: string): Promise<void> {
    if (!inFlight.delete(toolCallId) || inFlight.size > 0) return;
    const activeMs = Date.now() - batchStart;
    const peak = batchPeak;
    batchPeak = 0;
    if (runId && !parentBlocked) await observe({ kind: "concurrency", peak_workers: peak, active_ms: activeMs });
  }

  pi.on("session_start", async (_event, ctx) => { await restore(ctx); });

  pi.on("before_agent_start", async (trigger, ctx) => {
    lastCtx = ctx;
    compactionFailed = false;
    // Pi >= 1.3 only carries `prompt` on runs started by a user prompt.
    const direct = launch, focus = pendingFocus, restriction = pendingRestriction;
    pendingRestriction = undefined;
    launch = undefined;
    pendingFocus = undefined;
    if (!("prompt" in trigger) || !trigger.prompt.includes(MARKER)) return;
    if (parentBlocked && !runId) {
      const code = String(parentFailure?.error_code ?? "PARENT_PROVENANCE_UNAVAILABLE");
      return { message: { customType: "orchestration-blocker", display: true,
        content: `BLOCKED: parent orchestration continuation failed (${code}). Start a new Pi session after resolving the repository mismatch.` } };
    }
    limitStopped = null;
    await settle();
    if (runId || parentBlocked) {
      return { message: { customType: "orchestration-blocker", display: true,
        content: "BLOCKED: the previous parent run could not be settled. Resolve the provenance error before starting another run." } };
    }
    const args = ["start", "--worktree", ctx.cwd];
    const digest = createHash("sha256").update(trigger.prompt).digest("hex");
    if (direct?.cwd === ctx.cwd && direct.digest === digest) args.push("--delivery", direct.mode);
    targetCwd = ctx.cwd;
    const explicit = process.env.PI_TARGET_REPOSITORY;
    if (explicit) args.push("--repo", explicit);
    args.push(...leaseArgs());
    const result = await command(PARENT, args);
    runId = typeof result.run_id === "string" ? result.run_id : null;
    resetRunState();
    sourceOnlyRun = (restriction?.cwd === ctx.cwd && restriction?.digest === digest) ||
      trigger.prompt.includes("Source-only assessment. Use local read, grep, find and ls only.");
    if (runId) { lastRunId = runId; lastTerminal = null; persist(true); leaseGranted(result); }
    if (focus?.cwd === ctx.cwd && focus.digest === digest) reviewFocus = focus;
    directRun = result.delivery as Json | undefined;
    parentBlocked = !runId || result.status !== "IN_PROGRESS";
    parentFailure = parentBlocked ? result : null;
    if (parentBlocked) {
      diagnose("start", result);
      const code = typeof result.blocker_code === "string" ? result.blocker_code : "PARENT_PROVENANCE_UNAVAILABLE";
      ctx.ui.notify(`Parent orchestration blocked: ${code}`, "error");
      return { message: { customType: "orchestration-blocker", display: true,
        content: `BLOCKED: parent orchestration initialization failed (${code}). Stop before repository inspection or workers. See orchestration-lifecycle diagnostic log.` } };
    }
    const started = await command(CONTEXT, ["start", runId!, ...ownerArgs()], { cwd: ctx.cwd });
    if (started.ok === false && LEASE_LOST.has(String(started.blocker_code))) {
      return detach({ ...started, error_code: started.blocker_code });
    }
    if (started.ok === false) diagnose("context_start", started);
    await configureLeadLimit();
    await configureFailureBudget();
    await configureWorkerSandbox();
    if (!runId) return;
    budget = initialBudgetState();
    startHeartbeat(result);
  });

  type ClaudeRoute = { block: string } | { approval: RouteApproval; step: StepApproval; backend: Json;
    canonical: string; backendModel: string; effort: string };
  /**
   * Checks shared by routed Claude calls: the preflighted executable is
   * unchanged, and model, effort, and mode are the routed step's. `model` may be
   * omitted only where the tool resolves it from the route (ClaudeWorker).
   */
  async function claudeRoute(input: Record<string, unknown>, approval: RouteApproval | null,
                             step: StepApproval | null, modelRequired: boolean): Promise<ClaudeRoute> {
    const backend = approval?.claudeBackend ?? null;
    if (!approval || !backend || !targetCwd) return { block: "MODEL_BACKEND_MISMATCH: no preflighted Claude backend" };
    const verification = await command(PREFLIGHT, [], { verify_backend: true,
      backend_identity: backend, cwd: targetCwd });
    if (verification.ok !== true) {
      approval.worktreeReady = false;
      return { block: "MODEL_BACKEND_MISMATCH: Claude bridge runtime changed since preflight" };
    }
    const canonical = input.model === undefined && !modelRequired ? step?.model : input.model;
    if (typeof canonical !== "string") {
      return { block: "MODEL_IDENTIFIER_UNSUPPORTED: routed Claude calls require an explicit canonical model" };
    }
    const mapping = resolveClaudeBackendModel(canonical);
    if (!mapping.ok) return { block: `${mapping.blocker_code}: no safe Claude Code model invocation` };
    if (!step || canonical !== step.model) {
      return { block: "MODEL_BACKEND_MISMATCH: Claude model was not approved by the routed preflight of this task" };
    }
    if (input.isolated === false) {
      return { block: "SESSION_ISOLATION_REQUIRED: routed Claude workers run isolated; pass state through explicit artifacts, not conversation history" };
    }
    if (!step.effort) {
      return { block: "REASONING_EFFORT_UNRESOLVED: the routed result assigns no reasoning effort to the Claude step" };
    }
    if (input.thinking !== undefined && input.thinking !== step.effort) {
      return { block: `REASONING_EFFORT_MISMATCH: the routed Claude step is assigned thinking=${step.effort}` };
    }
    if (input.mode !== undefined && input.mode !== step.mode) {
      return { block: `MUTATION_MODE_MISMATCH: the routed Claude step runs with mode=${step.mode}` };
    }
    return { approval, step, backend, canonical, backendModel: mapping.backend_model, effort: step.effort };
  }

  /**
   * Checks for a routed AskClaude call; returns a block reason or rewrites the call in place.
   * The bridge runs Claude Code in the Pi process directory, so only read-only
   * steps may use it; mutating steps run through ClaudeWorker.
   */
  async function guardAskClaude(call: { toolCallId: string; input: Record<string, unknown> },
                                approval: RouteApproval | null, step: StepApproval | null): Promise<string | undefined> {
    const route = await claudeRoute(call.input, approval, step, true);
    if ("block" in route) return route.block;
    if (route.step.mode === "full") {
      return `CLAUDE_WORKER_REQUIRED: mutating Claude step ${route.step.id} of task ${route.approval.taskId} runs through ClaudeWorker in its bound worktree; call ClaudeWorker with the same [pico-task ${route.approval.taskId}:${route.step.id}] prompt`;
    }
    const scope = await scopeCheck(targetCwd!, process.cwd());
    if (scope.ok !== true) {
      const code = typeof scope.blocker_code === "string" ? scope.blocker_code : "SESSION_REPOSITORY_MISMATCH";
      return `${code}: the Claude worker directory is outside the parent run's target repository`;
    }
    call.input.isolated = true;
    call.input.thinking = route.effort;
    call.input.mode = route.step.mode;
    call.input.model = route.backendModel;
    claudeCalls.set(call.toolCallId, { canonical: route.canonical, backend: route.backendModel });
    return undefined;
  }

  /**
   * Checks for a routed ClaudeWorker call and resolves its run: the pinned
   * executable, the bound worktree as working directory (read-only steps fall
   * back to the target checkout), and the routed model and effort.
   */
  async function guardClaudeWorker(call: { toolCallId: string; input: Record<string, unknown> },
                                   approval: RouteApproval | null, step: StepApproval | null): Promise<string | undefined> {
    const route = await claudeRoute(call.input, approval, step, false);
    if ("block" in route) return route.block;
    const { taskId } = route.approval;
    const workspace = workspaces.get(workspaceKey(taskId, route.step.id));
    if (route.step.mode === "full" && !workspace) {
      return `WORKER_WORKSPACE_UNBOUND: bind the prepared worktree first with orchestration_record {"action":"bind_workspace","task_id":"${taskId}","step_id":"${route.step.id}","path":...}`;
    }
    if (route.step.mode === "full" && workspace && inGitDirectory(workspace)) {
      return `WORKER_WORKSPACE_PROTECTED_PATH: bound worktree ${workspace} is inside a .git directory, where Claude Code denies every edit; create the worktree outside .git and bind it again`;
    }
    const cwd = workspace ?? targetCwd!;
    const scope = await scopeCheck(targetCwd!, cwd);
    if (scope.ok !== true) {
      const code = typeof scope.blocker_code === "string" ? scope.blocker_code : "SESSION_REPOSITORY_MISMATCH";
      return `${code}: the Claude worker directory is outside the parent run's target repository`;
    }
    // The preflight-pinned file, never a fresh PATH lookup: verify_backend just matched its identity.
    const executable = route.backend.backend_executable;
    if (typeof executable !== "string" || !executable) {
      return "MODEL_BACKEND_MISMATCH: the preflighted Claude identity names no executable";
    }
    call.input.model = route.canonical;
    call.input.thinking = route.effort;
    workerPlans.set(call.toolCallId, { executable, cwd, backendModel: route.backendModel, effort: route.effort,
      mode: route.step.mode, ...(workerSandbox ? { sandbox: workerSandbox } : {}), taskId, stepId: route.step.id, phase: route.approval.phase, canonical: route.canonical });
    return undefined;
  }

  /** Checks for a routed spawn_subagent call: the Codex model and thinking come from the route. */
  function guardCodex(input: Record<string, unknown>, approval: RouteApproval | null,
                      step: StepApproval | null): string | undefined {
    if (!approval || !step) return undefined; // unrouted exploration before any route_task
    if (!step.model) {
      return `MODEL_ASSIGNMENT_UNRESOLVED: the routed result binds no model to step ${step.id} of task ${approval.taskId}`;
    }
    if (!step.effort) {
      return `REASONING_EFFORT_UNRESOLVED: the routed result assigns no reasoning effort to step ${step.id}`;
    }
    if (input.model !== undefined && input.model !== step.model) {
      return `MODEL_BACKEND_MISMATCH: routed Codex step ${step.id} is assigned model=${step.model}`;
    }
    if (input.thinking !== undefined && input.thinking !== step.effort) {
      return `REASONING_EFFORT_MISMATCH: routed Codex step ${step.id} is assigned thinking=${step.effort}`;
    }
    if (step.mode === "full") {
      const workspace = workspaces.get(workspaceKey(approval.taskId, step.id));
      if (!workspace) {
        return `WORKER_WORKSPACE_UNBOUND: bind the prepared worktree first with orchestration_record {"action":"bind_workspace","task_id":"${approval.taskId}","step_id":"${step.id}","path":...}`;
      }
      if (typeof input.task !== "string" || !input.task.includes(workspace)) {
        return `WORKER_WORKSPACE_UNSTATED: the mutating Codex worker contract must name its bound worktree ${workspace}`;
      }
    }
    input.model = step.model;
    input.thinking = step.effort;
    if (input.label === undefined) input.label = `${approval.taskId}:${step.id}`;
    return undefined;
  }

  pi.on("tool_call", async (call, ctx) => {
    lastCtx = ctx;
    // No successful renewal for most of the lease's lifetime: stop before another owner may take it.
    if (leaseLapsed()) selfExpire();
    if (runId && sourceOnlyRun && !["read","grep","find","ls","route_task"].includes(call.toolName) &&
        !(call.toolName === "orchestration_record" && ["status","assess","finish"].includes(String(call.input.action))))
      return {block:true, reason:"SOURCE_ONLY: external tools, shell, workers and delivery are disabled."};
    if (delivering && !(call.toolName === "orchestration_record" && call.input.action === "status"))
      return { block: true, reason: "DELIVERY_IN_PROGRESS: wait for the candidate's delivery result" };
    if (limitStopped && !(call.toolName === "orchestration_record" && call.input.action === "status")) {
      return { block: true, terminate: true, reason: limitStopped };
    }
    if (runId && leadLimit?.reached && !(call.toolName === "orchestration_record"
        && (call.input.action === "status" || call.input.action === "finish"))) {
      return { block: true, reason: leadLimitBlock() };
    }
    if (!runId && !parentBlocked) return guardOutsideRun(call, ctx.cwd);
    if (parentBlocked && call.toolName !== "orchestration_record") {
      return { block: true, terminate: true,
        reason: "Parent orchestration provenance is blocked; only orchestration_record status is available" };
    }
    if (pendingReroutes.size > 0 && (WORKER_TOOLS.has(call.toolName) || isWorktreeAdd(call))) {
      return { block: true,
        reason: `PARENT_ROUTE_RECHECK_REQUIRED: rerun route_task and backend preflight for ${[...pendingReroutes].sort().join(", ")} before worker dispatch` };
    }
    if (scopeLatch && (WORKER_TOOLS.has(call.toolName) || isWorktreeAdd(call))) {
      return { block: true, reason: scopeLatchReason() };
    }
    if (integrating && WORKER_TOOLS.has(call.toolName)) {
      return { block: true, reason: `INTEGRATION_IN_PROGRESS: wave ${integrating} is integrating; finish with orchestration_record {"action":"integrate_end"} before launching workers` };
    }
    if (call.toolName === "message_subagent") {
      const id = call.input.subagent_id;
      if (typeof id !== "string" || !runSubagents.has(id)) {
        return { block: true, reason: "SESSION_SCOPE_VIOLATION: only subagents spawned in this parent run may be continued; spawn a fresh worker and pass state through explicit artifacts" };
      }
    }
    if (WORKER_TOOLS.has(call.toolName)) {
      // The heartbeat or an owned write can revoke this run while the call is awaiting preflight.
      const ownerRun = runId;
      const canDispatch = () => {
        if (runId === ownerRun && leaseLapsed()) selfExpire();
        return runId !== null && runId === ownerRun && !parentBlocked;
      };
      const stopped = { block: true, terminate: true,
        reason: "Parent run lost authority during worker admission. Check orchestration_record status." };
      const resolved = resolveWorker(call.toolName, call.input);
      if ("block" in resolved) return { block: true, reason: resolved.block };
      const { approval, step } = resolved;
      const taskId = approval?.taskId ?? null;
      let peer: PeerPlan | undefined;
      let repair: Packet | undefined;
      if (trioMode || isPeer(call.toolName)) {
        if (!approval?.trio || !step || !step.model || !step.effort || !step.backend ||
            step.backend.tool !== call.toolName || !targetCwd) {
          return { block: true, reason: "MODEL_BACKEND_MISMATCH: use the routed trio tool for a fresh step" };
        }
        if (!ctx.model || !ctx.modelRegistry.isUsingOAuth(ctx.model) ||
            approval.steps.get("codex_worker")?.model !== ctx.model.provider + "/" + ctx.model.id)
          return { block: true, reason: "MODEL_BACKEND_MISMATCH: restore the routed Codex lead and login" };
        const state = approval.trio;
        if (step.dependencies?.some(id => !state.done.has(id)))
          return { block: true, reason: "PARENT_ROUTE_STEPS_REQUIRED: complete dependencies before " + step.id };
        if (state.done.has(step.id)) {
          // A second producer call is an in-scope repair. No second route, specification or workspace.
          if (step.id !== "codex_worker" || step.mode !== "full" || state.integrated ||
              !state.packet || state.done.size !== approval.steps.size)
            return { block: true, reason: "REVIEW_ALREADY_RUN: only a fully reviewed, unintegrated implementation can reopen" };
          repair = state.packet;
        }
        if (isPeer(call.toolName)) {
          if (!state.packet || step.mode !== "read")
            return { block: true, reason: "REVIEW_PACKET_REQUIRED: call review_packet after production" };
          const backend = step.backend;
          if (typeof backend.backend_model !== "string" || typeof backend.backend_executable !== "string")
            return { block: true, reason: "MODEL_BACKEND_MISMATCH: missing review executable" };
          const identity = step.family === "gemini" ? {
            backend_executable: backend.backend_executable, backend_device: backend.backend_device,
            backend_inode: backend.backend_inode, backend_mtime_ns: backend.backend_mtime_ns, backend_size: backend.backend_size,
          } : approval.claudeBackend;
          const verified = await command(PREFLIGHT, [], { verify_backend: step.family, backend_identity: identity, cwd: targetCwd });
          if (verified.ok !== true) return { block: true, reason: "MODEL_BACKEND_MISMATCH: review CLI changed after preflight" };
          peer = { tool: call.toolName, backendModel: backend.backend_model, executable: backend.backend_executable,
            canonical: step.model, effort: step.effort, phase: approval.phase, taskId: approval.taskId,
            stepId: step.id, packet: state.packet, focus: reviewFocus?.[call.toolName] };
        }
      }
      if (approval && step && floorRerouted.has(approval.taskId) && !approval.trio) {
        if ([...inFlight.values()].some((worker) => worker.taskId === approval.taskId))
          return { block: true, reason: "PARENT_ROUTE_STEPS_REQUIRED: replacement route steps must run sequentially" };
        const order = [...approval.steps.keys()];
        const prior = order.slice(0, order.indexOf(step.id));
        const done = floorCompleted.get(approval.taskId) ?? new Set<string>();
        if (prior.some((id) => !done.has(id)))
          return { block: true, reason: `PARENT_ROUTE_STEPS_REQUIRED: complete earlier replacement route steps before ${step.id}` };
      }
      // Workers of different tasks may overlap only inside one declared wave.
      const others = [...inFlight.values()].filter((worker) => worker.taskId !== taskId);
      if (others.length > 0) {
        const wave = activeWave;
        const inWave = (task: string | null) => task !== null && wave !== null && wave.tasks.has(task);
        if (!inWave(taskId) || !others.every((worker) => inWave(worker.taskId))) {
          return { block: true, reason: "WAVE_UNDECLARED: workers of different tasks run concurrently only when every task is in the declared wave; call orchestration_record declare_wave first" };
        }
      }
      if (call.toolName === "AskClaude") {
        const reason = await guardAskClaude(call, approval, step);
        if (reason) return { block: true, reason };
      } else if (call.toolName === "ClaudeWorker") {
        const reason = await guardClaudeWorker(call, approval, step);
        if (reason) return { block: true, reason };
      } else if (call.toolName === "spawn_subagent") {
        const reason = guardCodex(call.input, approval, step);
        if (reason) return { block: true, reason };
      }
      // A step whose failure signature used up its retry budget is refused here, before any state is taken.
      if (!canDispatch()) {
        claudeCalls.delete(call.toolCallId);
        workerPlans.delete(call.toolCallId);
        return stopped;
      }
      if (approval && step && (peer || call.toolName === "ClaudeWorker" || call.toolName === "spawn_subagent")) {
        const refusal = await retryGate(approval.taskId, approval.phase, step.id);
        if (!canDispatch()) return stopped;
        if (refusal) {
          claudeCalls.delete(call.toolCallId);
          workerPlans.delete(call.toolCallId);
          return { block: true, reason: refusal };
        }
      }
      // Workers must never write to the parent checkout: compare it before and after.
      const before = await snapshot();
      if (!canDispatch()) return stopped;
      if (!before.ok) {
        claudeCalls.delete(call.toolCallId);
        workerPlans.delete(call.toolCallId);
        // Nothing started, so nothing is unverified: this call alone is refused and the run is not latched.
        const record = scopeRecord("unverifiable", "before", false,
          { taskId, stepId: step?.id ?? null, tool: call.toolName }, null, before);
        diagnoseScope({ ...record, blocker_code: SCOPE_UNVERIFIABLE });
        await observe(record);
        return { block: true, reason: `${SCOPE_UNVERIFIABLE}: could not snapshot the parent checkout before the worker call (${describeFailure(before.failure)}); the worker was not started. Retry the call; if the checkout is slow, raise ${SNAPSHOT_TIMEOUT_ENV} for the next run` };
      }
      if (approval?.trio && step) {
        const state = approval.trio;
        if (approvals.get(approval.taskId) !== approval || state.reopening || state.integrated ||
            state.done.has(step.id) !== !!repair ||
            [...inFlight.values()].some(w => w.taskId === taskId && (repair || w.stepId === step.id)))
          return { block: true, reason: "TRIO_STEP_CONFLICT: approval changed or step is already running" };
        if (repair) {
          if (state.packet !== repair || workspaces.get(workspaceKey(approval.taskId, step.id)) !== repair.checkout)
            return { block: true, reason: "REVIEW_STALE: candidate binding changed" };
          state.reopening = true;
          try {
            const live = await snapshot(repair.checkout);
            if (!live.ok || live.snapshot.digest !== repair.revision)
              return { block: true, reason: "REVIEW_STALE: reroute the changed candidate" };
            if (!canDispatch() || integrating || approvals.get(approval.taskId) !== approval) return stopped;
            const reopened = await eventUnlessRefused({ kind: "repair_round", phase: approval.phase,
              revision: repair.revision }, new Set(["REPAIRS_EXHAUSTED", "REPAIR_NO_PROGRESS", "REPAIR_NOT_READY"]));
            if (reopened.ok === false)
              return { block: true, reason: String(reopened.error_code) + ": no repair launched. Report unresolved findings." };
            if (!canDispatch() || approvals.get(approval.taskId) !== approval) return stopped;
            state.packet = undefined;
            state.decided = false;
            state.clear.clear();
            state.blocker = false;
            for (const id of state.done) if (id !== "codex_specifier") state.done.delete(id);
            if (floorRerouted.has(approval.taskId)) floorCompleted.set(approval.taskId, new Set(state.done));
          } finally {
            state.reopening = false;
          }
        }
        if (peer) peerPlans.set(call.toolCallId, peer);
      }
      snapshots.set(call.toolCallId, before.snapshot);
      // A routed task started while no worker runs and no wave is declared is a single-task wave: record it
      // here so the lead need not. Concurrent work still needs the lead's declare_wave (gate above).
      // Only a mutating step starts one, and only when the task has no open wave in its current route epoch:
      // a read-only step (specifier, reviewer) never adds a wave, so after integration the phase keeps pointing
      // at the integrated wave. A task that mutates again after integration starts a new one.
      if (taskId && approval && step?.mode === "full" && inFlight.size === 0 && activeWave === null &&
          ![...implicitOpen].some(([id, members]) => members.includes(taskId)
            && implicitEpoch.get(id) === (routeEpochs.get(taskId) ?? 0))) {
        await recordImplicitWave(taskId);
        if (!canDispatch()) return stopped;
      }
      // A mutating step that starts in an already bound worktree re-marks the task as unintegrated, so work done
      // after an earlier integration (no new bind) can never leave COMPLETED passing without integration.
      if (runId && taskId && approval && step?.mode === "full") {
        await observe({ kind: "checkpoint", phase: approval.phase, reason: "worker_approval", workspace_bound: true });
        if (!canDispatch()) return stopped;
        recordBound.add(taskId);
      }
      if (approval && step && floorRerouted.has(approval.taskId) && !approval.trio) {
        const order = [...approval.steps.keys()];
        const done = floorCompleted.get(approval.taskId) ?? new Set<string>();
        for (const later of order.slice(order.indexOf(step.id))) done.delete(later);
        floorCompleted.set(approval.taskId, done);
      }
      if (inFlight.size === 0) batchStart = Date.now();
      inFlight.set(call.toolCallId, { taskId, stepId: step?.id ?? null, tool: call.toolName,
        phase: peer?.phase ?? workerPlans.get(call.toolCallId)?.phase ?? (call.toolName === "spawn_subagent" && step ? approval?.phase : undefined) });
      // The activity entry carries what a lead directive event used to: task, step, route, and a digest of
      // the worker contract (never its text).
      const fields = call.input as Record<string, unknown>;
      const contract = [fields.prompt, fields.task, fields.message]
        .find((value): value is string => typeof value === "string" && value.length > 0);
      const parts = contract ? contractParts(contract) : null;
      if (runId) await observe({ kind: "activity", status: "started", tool: call.toolName,
        task_id: taskId, step_id: step?.id ?? null,
        ...(approval ? { route: approval.route } : {}),
        ...(peer ? { prompt_digest: peer.packet.digest } : {}),
        ...(contract && parts ? { prompt_digest: createHash("sha256").update(contract).digest("hex"),
                                  ...(parts.excerpt ? { prompt_excerpt: rawWindow(parts.excerpt, EXCERPT_CHARS) } : {}),
                                  ...(parts.goal ? { goal: rawWindow(parts.goal, GOAL_CHARS) } : {}) } : {}) });
      if (!canDispatch()) return stopped;
      batchPeak = Math.max(batchPeak, inFlight.size);
      workerStarts.set(call.toolCallId, Date.now());
      if (peer) {
        autoWorkers.add(workspaceKey(peer.phase, peer.stepId));
        await observe({ kind: "worker", phase: peer.phase, step_id: peer.stepId, status: "in_progress", only_if_open: true,
          model: peer.canonical, backend: peerBackend(peer.tool), backend_model: peer.backendModel, reasoning_effort: peer.effort });
      }
      const plan = workerPlans.get(call.toolCallId);
      // A routed Codex step: the validated model and reasoning effort are recorded here, so the record names
      // which model ran even when the lead records nothing. The lead's own worker event still wins.
      if (call.toolName === "spawn_subagent" && approval && step?.model) {
        autoWorkers.add(workspaceKey(approval.phase, step.id));
        await observe({ kind: "worker", phase: approval.phase, step_id: step.id, status: "in_progress", only_if_open: true, model: step.model,
          ...(step.effort ? { reasoning_effort: step.effort } : {}) });
      }
      // Observational: the lead may record the worker itself; the tool_result handler records its terminal status.
      if (plan) autoWorkers.add(workspaceKey(plan.phase, plan.stepId));
      if (plan) await observe({ kind: "worker", phase: plan.phase, step_id: plan.stepId, status: "in_progress", only_if_open: true,
        model: plan.canonical, backend: "claude-code", backend_model: plan.backendModel, reasoning_effort: plan.effort });
      if (!canDispatch()) return stopped;
    }
    if (call.toolName === "route_task") {
      const task = (call.input.classified_task ?? {}) as Json;
      if (typeof task.id === "string") {
        if (trioMode && (approvals.get(task.id)?.trio?.reopening || [...inFlight.values()].some(w => w.taskId === task.id)))
          return { block: true, reason: "TRIO_STEP_CONFLICT: wait for all reviewers before rerouting" };
        // Re-routing a task replaces only that task's approval.
        approvals.delete(task.id);
        pendingRoutes.set(call.toolCallId, task.id);
      }
    }
    if (isWorktreeAdd(call) && !worktreeReady()) {
      return { block: true, reason: "Implementation worktree requires successful routed backend preflight" };
    }
    const backend = anyClaudeBackend();
    if (isWorktreeAdd(call) && backend && targetCwd) {
      const verification = await command(PREFLIGHT, [], { verify_backend: true,
        backend_identity: backend, cwd: targetCwd });
      if (verification.ok !== true) {
        blockAllWorktrees();
        return { block: true, reason: "MODEL_BACKEND_MISMATCH: Claude bridge runtime changed since preflight" };
      }
    }
  });

  pi.on("tool_result", async (result, ctx) => {
    const worker = inFlight.get(result.toolCallId);
    // pi-subagent-workflows 0.2 can return a normal tool result on a CLI error or a hard timeout.
    // Pi can also expose a peer failure in details without setting the result event's isError.
    let rejected: string | undefined;
    if (trioMode && worker?.taskId && worker.stepId && !result.isError) {
      const details = (result.details ?? {}) as Json;
      const task = approvals.get(worker.taskId);
      if (result.toolName === "spawn_subagent") {
        const response = result.content.filter(item => item.type === "text").map(item => item.text).join("\n")
          .replace(/^subagent_id:[^\n]*\n/, "").trim();
        if (typeof details.subagent_id !== "string" || !response || details.error ||
            /^(?:ERROR \[|\[hard timeout|(?:API |Provider )?Error:)/i.test(response))
          rejected = "MODEL_INVOCATION_FAILED";
        else if (!task || details.model !== task.steps.get(worker.stepId)?.model)
          rejected = "MODEL_BACKEND_MISMATCH";
      } else if (isPeer(result.toolName) && (details.ok !== true || details.error ||
          details.packet_digest !== task?.trio?.packet?.digest)) {
        rejected = typeof details.error === "string" ? details.error : "REVIEW_INVALID";
      }
      if (rejected) result = { ...result, isError: true, details: { ...details, error: rejected, blocker_code: rejected } };
    }
    if (result.toolName === "spawn_subagent" && !result.isError) {
      const id = ((result.details ?? {}) as Json).subagent_id;
      if (typeof id === "string") {
        spawnedSubagents.set(id, ctx.cwd);
        if (worker?.taskId && worker.stepId) subagentTasks.set(id, { taskId: worker.taskId, stepId: worker.stepId });
        if (runId && !runSubagents.has(id)) {
          await observe({ kind: "spawn" });
          await observe({ kind: "activity", status: "spawned", tool: "spawn_subagent",
            task_id: worker?.taskId ?? null, step_id: worker?.stepId ?? null, subagent_id: id });
        }
      }
    }
    await workerFinished(result.toolCallId);
    if (runId && worker) {
      // What the worker returned, bounded: the first part of its final text, a digest of all of it, and the
      // commit it reports. This replaces the lead's feedback events; the full text stays in the Pi transcript.
      const text = result.content.filter((item) => item.type === "text").map((item) => item.text).join("\n");
      const commit = isPeer(worker.tool) ? undefined : reportedCommit(text);
      await observe({ kind: "activity", status: result.isError ? "failed" : "finished",
        tool: worker.tool, task_id: worker.taskId, step_id: worker.stepId,
        ...(text ? { ...(isPeer(worker.tool) ? {} : { result_summary: rawWindow(text, SUMMARY_CHARS) }),
                     result_digest: createHash("sha256").update(text).digest("hex") } : {}),
        ...(commit ? { commit_sha: commit } : {}) });
    }
    const before = snapshots.get(result.toolCallId);
    snapshots.delete(result.toolCallId);
    if (runId && before) {
      const blocker = await verifyAfterWorker(worker ? { taskId: worker.taskId, stepId: worker.stepId, tool: worker.tool }
        : { taskId: null, stepId: null, tool: result.toolName }, before);
      if (blocker) {
        claudeCalls.delete(result.toolCallId);
        return { content: [...result.content, { type: "text" as const, text: blocker }] };
      }
    }
    if (runId && worker?.taskId && worker.stepId && !result.isError && !(result.details as Json | undefined)?.error) {
      const trio = approvals.get(worker.taskId)?.trio;
      if (trio && (!isPeer(worker.tool) || ((result.details as Json)?.ok === true &&
          (result.details as Json)?.packet_digest === trio.packet?.digest))) {
        trio.done.add(worker.stepId);
        if (isPeer(worker.tool) && (result.details as Json)?.verdict === "findings")
          { planning.flagReview(); if (planning.revision) persist(true); }
        if (isPeer(worker.tool) && (result.details as Json)?.blocker === true) trio.blocker = true;
        if (isPeer(worker.tool) && (result.details as Json)?.verdict === "clear") trio.clear.add(worker.stepId);
      }
    }
    if (runId && worker?.taskId && worker.stepId && !result.isError &&
        !(result.details as Json | undefined)?.error && floorRerouted.has(worker.taskId)) {
      const completed = floorCompleted.get(worker.taskId) ?? new Set<string>();
      completed.add(worker.stepId);
      floorCompleted.set(worker.taskId, completed);
    }
    if (runId && !parentBlocked && WORKER_TOOLS.has(result.toolName)) {
      const started = workerStarts.get(result.toolCallId);
      workerStarts.delete(result.toolCallId);
      const details = (result.details ?? {}) as Json;
      if (result.toolName === "AskClaude") {
        if (claudeCalls.has(result.toolCallId)) {
          await observe({ kind: "usage", backend: "claude-code",
            duration_ms: count(details.executionTime) ?? (started ? Date.now() - started : null) });
        }
      } else if (result.toolName === "ClaudeWorker" || isPeer(result.toolName)) {
        // Only a run the guard resolved reports usage; a blocked call never started Claude Code.
        if (typeof details.task_id === "string") {
          const usage = (details.usage ?? {}) as Json;
          const cost = usage.cost_usd;
          await observe({ kind: "usage", backend: isPeer(result.toolName) ? peerBackend(result.toolName) : "claude-code",
            duration_ms: count(details.elapsed_ms) ?? (started ? Date.now() - started : null),
            input_tokens: count(usage.input_tokens), output_tokens: count(usage.output_tokens),
            cached_tokens: count(usage.cached_tokens), total_tokens: count(usage.total_tokens),
            ...(count(usage.cache_write_tokens) === null ? {} : { cache_write_tokens: count(usage.cache_write_tokens) }),
            ...(typeof cost === "number" && Number.isFinite(cost) && cost >= 0 ? { estimated_cost_usd: cost } : {}) });
          // The worker's own terminal status, so a lead that never records it leaves nothing in_progress.
          // An abort (lease loss, user stop) is blocked; any other failure is failed. `only_if_open` makes this
          // the raw result only: it never overrides a status the lead already recorded, and the lead may later
          // record a different judgment (completed -> failed/blocked with a blocker code) or add its own code.
          if (worker?.phase && worker.stepId) {
            const code = failureCode(details);
            await recordWorkerFailure(worker, result.isError === true, details, code);
            await observe({ kind: "worker", phase: worker.phase, step_id: worker.stepId, only_if_open: true,
              ...(result.isError ? { status: details.error === "ABORTED" ? "blocked" : "failed", blocker_code: code }
                                 : { status: "completed" }) });
          }
        }
      } else {
        // A late result can be observed, but only a worker admitted by this run can grant a handle.
        if (worker && result.toolName === "spawn_subagent" && typeof details.subagent_id === "string" && !result.isError) {
          runSubagents.add(details.subagent_id);
        }
        // The worker's own terminal status, like ClaudeWorker's: it never overrides one the lead recorded.
        if (worker?.phase && worker.stepId && result.toolName === "spawn_subagent") {
          const code = failureCode(details);
          await recordWorkerFailure(worker, result.isError === true, details, code);
          await observe({ kind: "worker", phase: worker.phase, step_id: worker.stepId, only_if_open: true,
            ...(result.isError ? { status: "failed", blocker_code: code } : { status: "completed" }) });
        }
        const usage = (details.usage ?? {}) as Json;
        await observe({ kind: "usage", backend: "pi-subagent",
          duration_ms: count(details.elapsedMs) ?? (started ? Date.now() - started : null),
          input_tokens: count(usage.input), output_tokens: count(usage.output),
          cached_tokens: count(usage.cacheRead), total_tokens: count(usage.totalTokens),
          ...(count(usage.cacheWrite) === null ? {} : { cache_write_tokens: count(usage.cacheWrite) }) });
      }
    }
    if (worker?.taskId && isPeer(worker.tool) && (result.details as Json)?.error === "REVIEW_INSUFFICIENT") {
      const digest = approvals.get(worker.taskId)?.trio?.packet?.digest;
      if (digest && digest === (result.details as Json).packet_digest) { planning.flagReview(); if (planning.revision) persist(true); }
    }
    if (worker?.taskId && isPeer(worker.tool) && !rejected && !result.isError &&
        (result.details as Json)?.verdict === "findings") {
      const writable = approvals.get(worker.taskId)?.steps.get("codex_worker")?.mode === "full";
      const next = writable
        ? "After all reviews, verify each claim. For confirmed defects call spawn_subagent again with the same " +
          worker.taskId + ":codex_worker label and bound path. Repair and test together, then freeze new evidence and repeat reviews."
        : "Keep this audit read-only. For an authorized fix, route a separate implementation task for the confirmed defects.";
      const reminder = planning.summary()?.review_pending && planning.revision < 6
        ? " Reassess the affected assumption with verified evidence via assess." : "";
      return { content: [...result.content, { type: "text" as const, text: next + reminder }] };
    }
    if (rejected) return { isError: true, content: [...result.content, { type: "text" as const,
      text: "Trio step incomplete (" + rejected + "). Check the worker result before continuing." }] };
    if (result.toolName === "AskClaude") {
      const models = claudeCalls.get(result.toolCallId);
      claudeCalls.delete(result.toolCallId);
      if (!models) return;
      const details = result.details as { error?: boolean } | undefined;
      if (details?.error === true || result.isError) {
        const message = result.content.filter((item) => item.type === "text").map((item) => item.text).join(" ");
        const code = classifyClaudeInvocationError(message);
        return { content: [...result.content, { type: "text" as const,
          text: `Orchestration blocker: ${code}. Canonical model: ${models?.canonical ?? "unknown"}; Claude Code model: ${models?.backend ?? "unknown"}. Do not infer entitlement from an ambiguous backend error.` }] };
      }
      return;
    }
    if (!runId || parentBlocked || result.toolName !== "route_task") return;
    const pending = pendingRoutes.get(result.toolCallId);
    pendingRoutes.delete(result.toolCallId);
    const details = result.details as { result?: Json; blocker_code?: unknown } | undefined;
    const route = details?.result;
    if (!route || route.ok !== true || details?.blocker_code !== undefined) {
      if (pending) approvals.delete(pending);
      const reported = typeof details?.blocker_code === "string" ? details.blocker_code
        : typeof route?.blocker_code === "string" ? route.blocker_code : "ROUTING_FAILED";
      const code = /^[A-Z][A-Z0-9_]{0,99}$/.test(reported) ? reported : "ROUTING_FAILED";
      await event({ kind: "phase", phase: "routing", status: "blocked", blocker_code: code });
      return;
    }
    const classification = route.classification as { base?: { id?: string }; effective?: { task_type?: string } } | undefined;
    const phase = classification?.base?.id ?? pending ?? "routing";
    const taskId = phase;
    approvals.delete(taskId);
    lastPhase = phase;
    const summary = routingSummary(route);
    const recorded = await eventUnlessRefused({ kind: "phase", phase, status: "in_progress", route: route.selected_route,
      policy_version: route.policy_version, ...(summary ? { routing: summary } : {}), route_task_result: route },
      new Set([DIFF_UNDERRATED]));
    if (recorded.ok === false && recorded.error_code === DIFF_UNDERRATED) {
      // A PATH_FLOOR re-route the new result does not cover: the run stays active and the re-route is still required.
      pendingReroutes.add(taskId);
      return { content: [...result.content, { type: "text" as const,
        text: `NEXT STEP (${DIFF_UNDERRATED}): the run is active and not stopped. This route result does not cover the floored paths of task ${taskId}'s diff, so it is not approved. Add those paths to its files_or_areas and call route_task again.` }] };
    }
    if (recorded.ok === false) {
      if (parentFailure?.error_code === "PARENT_EVENT_CONFLICT") pendingReroutes.add(taskId);
      return { content: [...result.content, { type: "text" as const,
        text: "Parent provenance update failed. Implementation is blocked." }] };
    }
    const check = await command(PREFLIGHT, [], {
      route_task_result: route,
      available_tools: pi.getActiveTools(),
      cwd: targetCwd,
    });
    if (check.ok !== true) {
      const code = typeof check.blocker_code === "string" ? check.blocker_code : "MODEL_BACKEND_UNAVAILABLE";
      await event({ kind: "phase", phase, status: "blocked", blocker_code: code });
      if (typeof check.step_id === "string") {
        await event({ kind: "worker", phase, step_id: check.step_id, model: check.model,
                      backend_model: check.backend_model ?? null,
                      status: "blocked", blocker_code: code,
                      installed_backend_version: check.installed_backend_version ?? null,
                      required_backend_version: check.required_backend_version ?? null });
      }
      return { content: [...result.content, { type: "text" as const,
        text: `Backend preflight BLOCKED: ${code}. No implementation worktree may be created.` }] };
    }
    const checked = (Array.isArray(check.checked_steps) ? check.checked_steps : []) as Json[];
    const claude = checked.find((step) => step.backend === "claude");
    const steps = new Map<string, StepApproval>();
    const plannedSteps = ((route.execution_plan as Json | undefined)?.steps ?? []) as Json[];
    for (const planned of plannedSteps) {
      if (typeof planned.id !== "string" || typeof planned.family !== "string") continue;
      const preflighted = checked.find((item) => item.step_id === planned.id);
      steps.set(planned.id, { id: planned.id, family: planned.family,
        backend: preflighted, dependencies: planned.depends_on as string[],
        model: typeof preflighted?.model === "string" ? preflighted.model : assignedModel(route, planned),
        effort: assignedEffort(route, planned.id),
        mode: planned.mutation_permission === "allowed" ? "full" : "read" });
    }
    approvals.set(taskId, { taskId, route: String(route.selected_route), phase, worktreeReady: !parentBlocked,
      taskType: typeof classification?.effective?.task_type === "string" ? classification.effective.task_type : null,
      claudeBackend: claude ? { backend_executable: claude.backend_executable,
        backend_version_output: claude.backend_version_output,
        backend_device: claude.backend_device, backend_inode: claude.backend_inode } : null,
      ...(route.execution_profile === "trio" ? { trio: { done: new Set<string>(), clear: new Set<string>(), decided: false } } : {}),
      steps, result: route });
    pendingReroutes.delete(taskId);
    // Worker approval is a resume checkpoint: the parent checkout as approved.
    await event({ kind: "checkpoint", phase, reason: "worker_approval" });
    const claudeEffort = claude ? assignedEffort(route, claude.step_id) : null;
    const gemini = checked.find(item => item.backend === "gemini");
    if (gemini) await event({ kind: "worker", phase, step_id: gemini.step_id, status: "not_started",
      model: gemini.model, backend: "antigravity-cli", backend_model: gemini.backend_model,
      reasoning_effort: assignedEffort(route, gemini.step_id) });
    if (claude) await event({ kind: "worker", phase, step_id: claude.step_id,
      status: "not_started", model: claude.model, backend: "claude-code",
      backend_model: claude.backend_model,
      ...(claudeEffort ? { reasoning_effort: claudeEffort } : {}),
      installed_backend_version: claude.installed_backend_version });
    return { content: [...result.content, { type: "text" as const,
      text: `Backend preflight READY for task ${taskId} with the exact routed models and tools. Model entitlement remains unverified until invocation. Attribute its workers as "${taskId}:<step_id>".` }] };
  });

  function reply(ok: boolean, text: string, result: Json = {}) {
    return { content: [{ type: "text" as const, text }],
             details: { ok, active: runId !== null, run_id: runId, result } };
  }

  /**
   * Record a single-task wave for a task the lead started without declaring one. Telemetry-grade: a refused
   * write is diagnosed and leaves no wave, so the previous behaviour (no wave) applies and nothing blocks.
   */
  async function recordImplicitWave(taskId: string): Promise<void> {
    if (!runId || parentBlocked) return;
    // One implicit wave per task: it is never grown, and it never lets tasks run concurrently (the gate counts
    // only an explicit declare_wave, which also checks write-scope overlap and the parallel limit).
    // Unique across processes (a resumed run has no counter), so a repeated task never reuses an integrated wave.
    const id = `auto-${randomBytes(4).toString("hex")}-${taskId}`.slice(0, 128);
    if (!await observe({ kind: "wave", wave_id: id, task_ids: [taskId], status: "declared" })) return;
    implicitOpen.set(id, [taskId]);
    implicitEpoch.set(id, routeEpochs.get(taskId) ?? 0);
  }

  async function declareWave(waveId: string, tasks: { task_id: string; write_scope: string[] }[]) {
    if (integrating) return reply(false, `BLOCKED: INTEGRATION_IN_PROGRESS: wave ${integrating} is still integrating.`);
    if (inFlight.size > 0) return reply(false, "BLOCKED: WAVE_WORKERS_IN_FLIGHT: wait for running workers before declaring the next wave.");
    const ids = tasks.map((task) => task.task_id);
    if (ids.length === 0 || new Set(ids).size !== ids.length) {
      return reply(false, "BLOCKED: WAVE_SCOPE_INVALID: a wave lists one or more distinct task ids.");
    }
    const unsafe = tasks.flatMap((task) => task.write_scope.filter((entry) => scopePrefix(entry) === null));
    if (unsafe.length > 0) {
      return reply(false, `BLOCKED: WAVE_SCOPE_INVALID: write scopes are repository-relative paths or globs without "..": ${unsafe.slice(0, 3).join(", ")}`);
    }
    const unrouted = ids.filter((id) => !approvals.has(id));
    if (unrouted.length > 0) {
      return reply(false, `BLOCKED: WAVE_TASK_UNROUTED: route every wave task first (${unrouted.join(", ")}).`);
    }
    const limits = await command(AUTONOMY, ["limits", "--worktree", targetCwd ?? "."]);
    if (limits.ok === false) {
      return reply(false, `BLOCKED: ${String(limits.blocker_code ?? "AUTONOMY_POLICY_INVALID")}: .pi/autonomy.yaml could not be read.`, limits);
    }
    const limit = count(limits.parallel_tasks) || DEFAULT_PARALLEL_TASKS;
    if (tasks.length > limit) {
      return reply(false, `BLOCKED: WAVE_LIMIT_EXCEEDED: the wave has ${tasks.length} tasks; limits.parallel_tasks is ${limit}. Defer the rest to the next wave.`);
    }
    for (let left = 0; left < tasks.length; left += 1) {
      for (let right = left + 1; right < tasks.length; right += 1) {
        for (const a of tasks[left].write_scope) {
          const b = tasks[right].write_scope.find((entry) => scopesOverlap(a, entry));
          if (b !== undefined) {
            return reply(false, `BLOCKED: WAVE_SCOPE_OVERLAP: ${tasks[left].task_id} (${a}) and ${tasks[right].task_id} (${b}) may write the same paths; run them in different waves.`);
          }
        }
      }
    }
    if (!await event({ kind: "wave", wave_id: waveId, task_ids: ids, status: "declared" })) {
      return reply(false, "BLOCKED: parent provenance update failed; see diagnostic log.", parentFailure ?? {});
    }
    activeWave = { id: waveId, tasks: new Map(tasks.map((task) => [task.task_id, task.write_scope])) };
    // An implicit wave whose tasks all joined this wave is superseded; any other stays open and visible.
    for (const [id, members] of implicitOpen) {
      if (members.every((task) => ids.includes(task))) { implicitOpen.delete(id); implicitEpoch.delete(id); }
    }
    return reply(true, `Wave ${waveId} declared with ${ids.length} task(s) (limit ${limit}). Launch all their ready workers in one tool batch, each attributed "<task_id>:<step_id>".`,
      { wave_id: waveId, task_ids: ids, parallel_tasks: limit });
  }

  /** Floored changed paths of a verdict: what a re-route must cover. */
  function flooredOf(matches: unknown[]): string[] {
    return [...new Set(matches.flatMap((match) => Array.isArray((match as Json).matched_paths)
      ? (match as Json).matched_paths as string[] : []))].sort();
  }

  /**
   * Record an underrated verdict as a PATH_FLOOR re-route of the task (the parent re-runs the engine on the route
   * result and the floored paths) and re-route the task here exactly like an escalation. Returns the line naming the
   * task for the reply, or a refusal reply (the escalation limit, or a refused write).
   */
  async function requireReroute(taskId: string, approval: RouteApproval, verdict: Json, worktree: string | null) {
    const matches = Array.isArray(verdict.diff_path_floor_matches) ? verdict.diff_path_floor_matches : [];
    const toRoute = typeof (verdict.required as Json | null)?.route === "string" ? String((verdict.required as Json).route) : null;
    if (!toRoute) {
      return reply(false, `BLOCKED: ${DIFF_UNDERRATED}: the diff of task ${taskId} needs a stronger route and none is available; nothing was integrated.`, verdict);
    }
    const floored = flooredOf(matches);
    const recorded = await eventUnlessRefused({ kind: "diff_floors", phase: approval.phase, status: "underrated",
      from_route: approval.route, to_route: toRoute, capacity_raised: verdict.capacity_raised === true, matches,
      route_task_result: approval.result, paths: floored.slice(0, 200),
      ...(typeof verdict.head === "string" ? { head: verdict.head } : {}) }, new Set(["PARENT_ESCALATION_LIMIT"]));
    if (recorded.ok === false) {
      return recorded.error_code === "PARENT_ESCALATION_LIMIT"
        // A limit stops fail-closed and stays resumable: nothing is integrated, nothing else is blocked.
        ? reply(false, `BLOCKED: PARENT_ESCALATION_LIMIT: task ${taskId} has changed route too often to be re-routed again; its diff was not integrated. Finish the run PARTIAL or BLOCKED, or resume it later.`, recorded)
        : reply(false, "BLOCKED: parent provenance update failed; see diagnostic log.", parentFailure ?? {});
    }
    pendingReroutes.add(taskId);
    floorRerouted.add(taskId);
    floorCompleted.delete(taskId);
    if (integrating) integrationNeedsAbort = true;
    routeEpochs.set(taskId, (routeEpochs.get(taskId) ?? 0) + 1);
    approvals.delete(taskId);
    for (const key of [...workspaces.keys()]) if (key.startsWith(`${taskId}\u0000`)) workspaces.delete(key);
    // The floored worktree is kept and checked again after the re-route; the epoch's other bound paths go.
    const kept = flooredPaths.get(taskId) ?? new Set<string>();
    for (const path of boundPaths.get(taskId) ?? []) kept.add(path);
    if (worktree) kept.add(worktree);
    flooredPaths.set(taskId, kept);
    boundPaths.delete(taskId);
    for (const [id, tasks] of [...implicitOpen]) {
      if (id !== integrating && tasks.length === 1 && tasks[0] === taskId) { implicitOpen.delete(id); implicitEpoch.delete(id); }
    }
    return `${taskId} (ran ${approval.route}, needs ${toRoute}` +
      `${toRoute === approval.route ? " with a higher capacity" : ""}; floored paths ${floored.slice(0, 12).join(", ")})`;
  }

  function underratedReply(underrated: string[], tasks: string[], after: string) {
    // Not "BLOCKED": the run is active and its next step is the re-route (#69).
    return reply(false, `NEXT STEP (${DIFF_UNDERRATED}): the run is active and not stopped. ${after} ${underrated.join("; ")} ` +
      "touches path floors its classification did not cover. Add those paths to the task's files_or_areas, rerun " +
      "route_task and backend preflight, run the new route's steps in a fresh bound worktree, then integrate again.",
      { error_code: DIFF_UNDERRATED, tasks });
  }

  /**
   * Post-diff classification check, before a wave's worktrees are merged into the parent checkout: every worktree
   * bound for a member task in its current route epoch, and every worktree an earlier check found underrated, is
   * diffed and its real changed paths are matched against the built-in and project path floors of the route result
   * that ran (tools/diff_floor_check.py; the decision is routing_engine.check_diff_path_floors). A task whose diff
   * needs an earlier route in the policy precedence, or a higher capacity on the same route, is not integrated: the
   * parent record gets a PATH_FLOOR re-route, and the task is re-routed here exactly like an escalation, so the run
   * stays active and resumable. A member still pending a re-route, a task the record says may have written but with
   * nothing bound in this process, and anything unverifiable all refuse the integration. Returns the refusal reply, or
   * null when the wave may integrate.
   */
  async function diffFloorGate(members: string[], comparisonPath: string | null = targetCwd) {
    const pending = members.filter((id) => pendingReroutes.has(id));
    if (pending.length > 0) {
      return reply(false, `NEXT STEP (PARENT_ROUTE_RECHECK_REQUIRED): the run is active and not stopped. Rerun route_task and complete backend preflight for ${pending.join(", ")} before its wave integrates.`,
        { error_code: "PARENT_ROUTE_RECHECK_REQUIRED", tasks: pending });
    }
    const underrated: string[] = [];
    for (const taskId of members) {
      const current = new Set<string>(boundPaths.get(taskId) ?? []);
      for (const [key, path] of workspaces) if (key.startsWith(`${taskId}\u0000`)) current.add(path);
      const earlier = [...(flooredPaths.get(taskId) ?? [])].filter((path) => !current.has(path)).sort();
      if (current.size === 0 && earlier.length === 0) {
        if (!recordBound.has(taskId)) continue; // no worker of the task could have written a worktree
        return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: task ${taskId} may have changed a worktree, but none is bound in this session to check its diff; bind it again with bind_workspace.`);
      }
      if (current.size === 0) {
        return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: task ${taskId} was re-routed but its new route's worktree is not bound; bind it with bind_workspace before integrating.`);
      }
      const approval = approvals.get(taskId);
      if (!approval || !comparisonPath) {
        return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: task ${taskId} has a bound worktree but no route result to check its diff against.`);
      }
      if (approval.trio) {
        const refusal = await trioGate(approval);
        if (refusal) return reply(false, refusal);
      }
      if (floorRerouted.has(taskId)) {
        const completed = floorCompleted.get(taskId) ?? new Set<string>();
        const missing = [...approval.steps.keys()].filter((step) => !completed.has(step));
        if (missing.length) return reply(false, `BLOCKED: PARENT_ROUTE_STEPS_REQUIRED: complete the new route's steps for ${taskId}: ${missing.join(", ")}.`);
      }
      const changes = new Set<string>();
      for (const [path, allowMissing] of [...[...current].sort().map((path) => [path, false] as const),
                                          ...earlier.map((path) => [path, true] as const)]) {
        const verdict = await command(DIFF_FLOORS, [], { route_task_result: approval.result, worktree: path,
          parent_checkout: comparisonPath, ...(allowMissing ? { allow_missing: true } : {}) });
        const matches = Array.isArray(verdict.diff_path_floor_matches) ? verdict.diff_path_floor_matches : [];
        if (verdict.ok !== true) {
          diagnose("diff_floors", { ...verdict, error_code: DIFF_UNVERIFIABLE });
          return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: the diff of task ${taskId} in ${path} could not be checked against the path floors; nothing was integrated.`, verdict);
        }
        for (const changed of Array.isArray(verdict.changed_paths) ? verdict.changed_paths : []) {
          if (typeof changed === "string") changes.add(changed);
        }
        if (verdict.blocked !== true) {
          // Recorded only when the diff hit a floor, so the trace shows which floors the real diff matched.
          if (matches.length > 0) await observe({ kind: "diff_floors", phase: approval.phase, status: "passed", matches,
            ...(typeof verdict.head === "string" ? { head: verdict.head } : {}) });
          continue;
        }
        const line = await requireReroute(taskId, approval, verdict, path);
        if (typeof line !== "string") return line;
        underrated.push(line);
        break;
      }
      checkedChanges.set(taskId, changes);
    }
    if (underrated.length === 0) return null;
    return underratedReply(underrated, members.filter((id) => pendingReroutes.has(id)),
      "The wave was not integrated. The diff of");
  }

  /**
   * The same check on what was actually merged: the parent checkout's change since integrate_begin, against each
   * member's route result. A path that only other members' checked worktrees changed is left to those members; any
   * other path (the lead's own edits, a branch merged from elsewhere) counts for every member. Returns the refusal
   * reply, or null when the integration may end.
   */
  async function mergedFloorGate(members: string[]) {
    const pending = members.filter((id) => pendingReroutes.has(id));
    if (pending.length > 0) {
      return reply(false, `NEXT STEP (PARENT_ROUTE_RECHECK_REQUIRED): the run is active and not stopped. Rerun route_task and complete backend preflight for ${pending.join(", ")}; the wave can end its integration once the re-route is confirmed.`,
        { error_code: "PARENT_ROUTE_RECHECK_REQUIRED", tasks: pending });
    }
    const missing = members.filter((id) => !approvals.has(id));
    if (!integrationBase || !integrationPath || missing.length > 0) {
      return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: the merged change of the wave cannot be checked${missing.length ? ` (no route result for ${missing.join(", ")})` : ""}; the integration did not end.`);
    }
    const verdict = await command(DIFF_FLOORS, [], { operation: "parent", parent_checkout: integrationPath,
      base: integrationBase, members: members.map((id) => ({ task_id: id, route_task_result: approvals.get(id)!.result,
        exclude_paths: [...new Set(members.filter((other) => other !== id)
          .flatMap((other) => [...(checkedChanges.get(other) ?? [])]))]
          .filter((path) => !(checkedChanges.get(id) ?? new Set()).has(path)) })) });
    if (verdict.ok !== true) {
      diagnose("diff_floors", { ...verdict, error_code: DIFF_UNVERIFIABLE });
      return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: the merged change of the wave could not be checked against the path floors; the integration did not end.`, verdict);
    }
    if (verdict.blocked !== true) {
      const checkedWorkerChanges = members.some((id) => (checkedChanges.get(id)?.size ?? 0) > 0);
      const commitRequired = integrationPath !== targetCwd || checkedWorkerChanges;
      if (commitRequired && (typeof verdict.head !== "string" || verdict.head === integrationBase || verdict.changed_path_count === 0))
        return reply(false, "BLOCKED: INTEGRATION_COMMIT_REQUIRED: commit the integrated changes in the selected checkout before ending the wave.");
      if (commitRequired) {
        for (const id of members) {
          const checked = checkedChanges.get(id) ?? new Set<string>();
          const item = (Array.isArray(verdict.verdicts) ? verdict.verdicts : []).find((v: Json) => v.task_id === id) as Json | undefined;
          const paths = new Set(Array.isArray(item?.path_digests) ? item.path_digests : []);
          if ([...checked].some((path) => !paths.has(createHash("sha256").update(path).digest("hex"))))
            return reply(false, `BLOCKED: INTEGRATION_CHANGES_MISSING: the integrated commit does not include every checked path for ${id}.`);
        }
      }
      if (typeof verdict.head === "string" && integrationBase && integrating) {
        for (const item of (Array.isArray(verdict.verdicts) ? verdict.verdicts : []) as Json[]) {
          const approval = approvals.get(String(item.task_id));
          if (!approval || !Array.isArray(item.path_digests)) continue;
          if (!await event({ kind: "diff_floors", phase: approval.phase, status: "passed", operation: "parent",
            wave_id: integrating, base: integrationBase, head: verdict.head, path_digests: item.path_digests,
            matches: Array.isArray(item.diff_path_floor_matches) ? item.diff_path_floor_matches : [] }))
            return reply(false, "BLOCKED: parent provenance update failed; see diagnostic log.", parentFailure ?? {});
        }
      }
      return null;
    }
    const underrated: string[] = [];
    for (const item of (Array.isArray(verdict.verdicts) ? verdict.verdicts : []) as Json[]) {
      const taskId = String(item.task_id);
      const approval = approvals.get(taskId);
      if (item.blocked !== true || !approval) continue;
      const line = await requireReroute(taskId, approval, item, null);
      if (typeof line !== "string") return line;
      underrated.push(line);
    }
    return underratedReply(underrated, members.filter((id) => pendingReroutes.has(id)),
      `The integration did not end: restore the parent checkout to ${integrationBase} (its HEAD before integrate_begin), then call integrate_abort to release the wave and run the replacement route. The merged change of`);
  }

  async function integration(action: "integrate_begin" | "integrate_end" | "integrate_abort", requestedWaveId: string, requestedPath?: string) {
    // A latched scope check refuses integration progress; an abort (verified restore only) stays available.
    if (scopeLatch && action !== "integrate_abort") return reply(false, `BLOCKED: ${scopeLatchReason()}.`);
    // The lead names an implicitly recorded single-task wave as "auto".
    let waveId = requestedWaveId;
    if (requestedWaveId === "auto") {
      if (implicitOpen.size > 1) {
        return reply(false, `BLOCKED: WAVE_AUTO_AMBIGUOUS: ${implicitOpen.size} implicit waves are open (${[...implicitOpen.keys()].join(", ")}); name the one to integrate by its id.`);
      }
      if (implicitOpen.size === 0) {
        return reply(false, `BLOCKED: WAVE_UNKNOWN: "auto" names the one open implicit wave, and none is open${activeWave ? ` (the declared wave is ${activeWave.id})` : ""}.`);
      }
      waveId = [...implicitOpen.keys()][0];
    }
    const members = activeWave?.id === waveId ? [...activeWave.tasks.keys()] : implicitOpen.get(waveId);
    if (action === "integrate_begin") {
      if (!members) return reply(false, `BLOCKED: WAVE_UNKNOWN: ${waveId} is not an open wave.`);
      if (integrating) {
        if (integrating !== waveId || (requestedPath && requestedPath !== integrationPath))
          return reply(false, "BLOCKED: INTEGRATION_IN_PROGRESS: finish the current integration before changing its wave or checkout.");
        return reply(true, `Wave ${waveId} is already integrating.`);
      }
      if (inFlight.size > 0) {
        return reply(false, `BLOCKED: INTEGRATION_WORKERS_IN_FLIGHT: ${inFlight.size} worker call(s) are still running; integrate only between waves.`);
      }
      let path = targetCwd;
      if (requestedPath && targetCwd) {
        const checked = await command(SESSION_SCOPE, [], { operation: "worktree", target_cwd: targetCwd, path: requestedPath });
        if (checked.ok !== true || typeof checked.path !== "string")
          return reply(false, "BLOCKED: INTEGRATION_WORKTREE_INVALID: use an external linked worktree of the target repository.", checked);
        path = checked.path;
      }
      const underrated = await diffFloorGate(members, path);
      if (underrated) return underrated;
      const base = path ? await command(SESSION_SCOPE, [], { operation: "head", path }) : { ok: false };
      if (base.ok !== true || typeof base.head !== "string") {
        return reply(false, base.ok === true
          ? `BLOCKED: ${DIFF_UNVERIFIABLE}: the parent checkout has no HEAD to check the merged change against.`
          : `BLOCKED: ${DIFF_UNVERIFIABLE}: the parent checkout HEAD could not be resolved; retry integrate_begin.`);
      }
      const parentBefore = await snapshot();
      if (!parentBefore.ok) {
        diagnoseScope({ stage: "integrate_begin", ...parentBefore.failure });
        return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: cannot snapshot the parent checkout (${describeFailure(parentBefore.failure)}); retry integrate_begin.`);
      }
      const before = path === targetCwd ? parentBefore : await snapshot(path);
      if (!before.ok) {
        diagnoseScope({ stage: "integrate_begin", ...before.failure });
        return reply(false, `BLOCKED: ${DIFF_UNVERIFIABLE}: cannot snapshot the integration checkout (${describeFailure(before.failure)}).`);
      }
      if (path !== targetCwd && (parentBefore.snapshot.statusCount > 0 || before.snapshot.statusCount > 0))
        return reply(false, "BLOCKED: INTEGRATION_CHECKOUT_DIRTY: the parent and integration checkouts must be clean before external integration, including untracked paths.");
      if (!await event({ kind: "wave", wave_id: waveId, task_ids: members, status: "integrating", ...(requestedPath ? { integration_path: path } : {}) })) {
        return reply(false, "BLOCKED: parent provenance update failed; see diagnostic log.", parentFailure ?? {});
      }
      integrating = waveId;
      integrationPath = path;
      integrationParentSnapshot = parentBefore.snapshot.digest;
      integrationBase = base.head;
      integrationSnapshot = before.snapshot.digest;
      return reply(true, `Integration of wave ${waveId} (task${members.length === 1 ? "" : "s"} ${members.join(", ")}) started. Worker launches are refused until integrate_end.`);
    }
    if (integrating !== waveId || !members) return reply(false, `BLOCKED: INTEGRATION_NOT_STARTED: wave ${waveId} is not integrating.`);
    if (integrationPath !== targetCwd) {
      const parentNow = await snapshot();
      if (!parentNow.ok) {
        diagnoseScope({ stage: action, ...parentNow.failure });
        return reply(false, `BLOCKED: ${SCOPE_UNVERIFIABLE}: cannot verify the parent checkout (${describeFailure(parentNow.failure)}).`);
      }
      if (parentNow.snapshot.digest !== integrationParentSnapshot)
        return reply(false, "BLOCKED: INTEGRATION_PARENT_CHANGED: restore the parent checkout to its state at integration start before ending or aborting the wave.");
    }
    if (action === "integrate_abort") {
      const restored = await snapshot(integrationPath);
      if (!restored.ok) {
        diagnoseScope({ stage: "integrate_abort", ...restored.failure });
        return reply(false, `BLOCKED: ${SCOPE_UNVERIFIABLE}: the restored parent checkout could not be verified (${describeFailure(restored.failure)}); nothing is claimed about it. Retry integrate_abort.`);
      }
      if (!integrationSnapshot || restored.snapshot.digest !== integrationSnapshot)
        return reply(false, `BLOCKED: INTEGRATION_RESTORE_REQUIRED: restore the parent checkout exactly to its state before integrate_begin (${integrationBase}) before aborting.`);
      const abandoned = await eventUnlessRefused({ kind: "wave", wave_id: waveId, task_ids: members, status: "abandoned" },
        new Set(["INTEGRATION_RESTORE_REQUIRED"]));
      if (abandoned.ok === false) {
        if (abandoned.error_code === "INTEGRATION_RESTORE_REQUIRED")
          return reply(false, "BLOCKED: INTEGRATION_RESTORE_REQUIRED: the parent could not verify a clean restored baseline; finish PARTIAL and inspect the checkout.", abandoned);
        return reply(false, "BLOCKED: parent provenance update failed; see diagnostic log.", parentFailure ?? {});
      }
      integrating = null; integrationBase = null; integrationPath = null; integrationParentSnapshot = null; integrationSnapshot = null; integrationNeedsAbort = false;
      implicitOpen.delete(waveId); implicitEpoch.delete(waveId);
      if (activeWave?.id === waveId) activeWave = null;
      return reply(true, `Wave ${waveId} aborted after the parent checkout was restored. Start a new wave for replacement work.`);
    }
    if (integrationNeedsAbort) return reply(false, "BLOCKED: INTEGRATION_ABORT_REQUIRED: restore the parent checkout and call integrate_abort before replacement work.");
    const merged = await mergedFloorGate(members);
    if (merged) return merged;
    // Re-base: the parent's own merges are the new reference for later worker snapshots.
    const rebased = await snapshot();
    if (!rebased.ok) {
      diagnoseScope({ stage: "integrate_end", ...rebased.failure });
      return reply(false, `BLOCKED: ${SCOPE_UNVERIFIABLE}: could not snapshot the parent checkout to re-base later worker checks (${describeFailure(rebased.failure)}); the integration has not ended. Retry integrate_end.`);
    }
    snapshots.clear();
    if (!await event({ kind: "wave", wave_id: waveId, task_ids: members, status: "integrated" })) {
      return reply(false, "BLOCKED: parent provenance update failed; see diagnostic log.", parentFailure ?? {});
    }
    integrating = null;
    integrationBase = null; integrationPath = null; integrationParentSnapshot = null; integrationSnapshot = null;
    for (const id of members) {
      // Integrated: the parent record no longer counts the task as bound, and its checked worktrees are covered.
      const trio = approvals.get(id)?.trio;
      if (trio) trio.integrated = true;
      boundPaths.delete(id); flooredPaths.delete(id); checkedChanges.delete(id); recordBound.delete(id); floorRerouted.delete(id); floorCompleted.delete(id);
    }
    implicitOpen.delete(waveId);
    implicitEpoch.delete(waveId);
    if (activeWave?.id === waveId) activeWave = null;
    if (directRun) pendingDelivery = directRun.mode === "local"
      ? "Complete remaining work and validation, then call orchestration_record finish. Report the local branch and commit."
      : "Finish any remaining phases and call orchestration_record deliver.";
    return reply(true, `Wave ${waveId} integrated. ` +
      (pendingDelivery ?? "The parent checkout snapshot is re-based. Plan the next dependency-ready wave."),
      { wave_id: waveId, digest: rebased.snapshot.digest });
  }

  pi.registerTool({
    name: "orchestration_record",
    label: "Record parent orchestration outcome",
    description: "Parent only. assess needs a nested assessment after status. Use revision 0 initially, then supply the returned revision and evidence for the previous test. For local mode, finish after validation without GitHub writes. For direct GitHub delivery call deliver with the integration path, a PR-safe title, summary and criteria after completing the phases. It waits for CI and review and merges when authorized. Record phases, workers, child runs, mutation counts, concise numbered interaction summaries, or final status; bind mutating steps to prepared worktrees; declare waves; and bracket integration. Required fields by action: bind_workspace needs step_id and path; declare_wave needs wave_id and nonempty tasks; integrate_begin, integrate_end and integrate_abort need wave_id; event needs a nested event object, never a JSON string; finish needs status; status needs no other fields. A COMPLETED finish may include integrate_wave_id to explicitly end an already-begun integration through its normal checks before the completion checks, in one call. Do not record directive or feedback interactions: the extension records each worker call itself, with task, step, route, a contract excerpt and digest, and a bounded result summary, digest and commit (the full text stays in the Pi session transcript). Record a decision interaction only for your own judgment, with task/step ids and optional reply_to. Never include prompts, raw outputs, transcripts, or issue bodies.",
    parameters: providerObjectUnion([
      Type.Object({ action: Type.Literal("assess"), assessment: Assessment }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("status") }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("deliver"), path: Type.String({ minLength: 1 }),
        title: Type.String({ minLength: 1, maxLength: 200 }), summary: Type.String({ minLength: 1, maxLength: 4000 }),
        criteria: Type.Array(Type.String({ minLength: 1, maxLength: 500 }), { minItems: 1, maxItems: 20 }),
        mode: Type.Optional(Type.Union([Type.Literal("local"), Type.Literal("draft"), Type.Literal("merge")])) },
        { additionalProperties: false }),
      Type.Object({ action: Type.Literal("bind_workspace"), task_id: Type.Optional(Type.String()),
        step_id: Type.String(), path: Type.String() }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("declare_wave"), wave_id: Type.String({ pattern: `^${TAG_ID}$` }),
        tasks: Type.Array(Type.Object({ task_id: Type.String({ pattern: `^${TAG_ID}$` }),
          write_scope: Type.Array(Type.String()) }, { additionalProperties: false }), { minItems: 1 }) },
        { additionalProperties: false }),
      Type.Object({ action: Type.Literal("integrate_begin"), wave_id: Type.String(), path: Type.Optional(Type.String()) }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("integrate_end"), wave_id: Type.String() }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("integrate_abort"), wave_id: Type.String() }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("event"), event: EVENT }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("finish"), status: Type.Literal("COMPLETED"),
        integrate_wave_id: Type.Optional(Type.String({ minLength: 1 })),
        blocker_code: Type.Optional(Type.String()) }, { additionalProperties: false }),
      Type.Object({ action: Type.Literal("finish"),
        status: Type.Union([Type.Literal("BLOCKED"),
                            Type.Literal("FAILED"), Type.Literal("PARTIAL")]),
        blocker_code: Type.Optional(Type.String()) }, { additionalProperties: false }),
    ]),
    async execute(_id, params, signal, onUpdate) {
      if (!runId) {
        if (limitStopped) {
          return { content: [{ type: "text", text: limitStopped }],
                   details: { ok: false, active: false, run_id: lastRunId, result: { error_code: "LEAD_CALL_LIMIT" } } };
        }
        if (params.action === "status" && lastRunId && lastTerminal && !parentFailure) {
          return { content: [{ type: "text", text: `Parent orchestration run ${lastRunId} finalized (ok: false, active: false).` }],
                   details: { ok: false, active: false, run_id: lastRunId, result: lastTerminal } };
        }
        const result = parentFailure ?? { ok: false, error_category: "NoActiveParentRun" };
        diagnose(params.action, result);
        const code = typeof result.error_code === "string" && /^[A-Z][A-Z0-9_]{0,99}$/.test(result.error_code)
          ? ` (${result.error_code})` : "";
        return { content: [{ type: "text", text: `BLOCKED${code}: no active parent orchestration record. Start with /orchestrate <objective> in this Pi session, or resume the saved session; recorder writes outside that run are prohibited. See diagnostic log.` }],
                 details: { ok: false, active: false, run_id: null as string | null, result } };
      }
      if (params.action === "status" && pendingReroutes.size > 0 && !parentBlocked) {
        // Not "BLOCKED": a resumed lead is told to stop on BLOCKED, and this is its expected next step (#69).
        return { content: [{ type: "text", text: `NEXT STEP (PARENT_ROUTE_RECHECK_REQUIRED): the run is active and not stopped. Rerun route_task and complete backend preflight for ${[...pendingReroutes].sort().join(", ")}, then call status again before dispatching workers.` }],
          details: { ok: false, active: true, run_id: runId,
            result: { error_code: "PARENT_ROUTE_RECHECK_REQUIRED" } } };
      }
      if (params.action === "assess") {
        if (!statusReady || parentBlocked || pendingReroutes.size || delivering || limitStopped || leaseLapsed())
          return reply(false, "Assessment needs a successful active status and current routing.");
        const capabilities = new Set<string>();
        if (!sourceOnlyRun) {
          try { for (const name of pi.getActiveTools()) capabilities.add("tool:" + name); } catch { /* unavailable */ }
          try {
            for (const command of pi.getCommands())
              if (command.source === "skill") capabilities.add(command.name.startsWith("skill:") ? command.name : "skill:" + command.name);
          } catch { /* unavailable */ }
        }
        const decision = planning.assess(params.assessment, capabilities, !sourceOnlyRun);
        if (decision.ok) persist(true);
        return reply(decision.ok, "Advisory only. Required checks and routing still apply. " + JSON.stringify(decision), decision);
      }
      if (params.action === "deliver") {
        const canDispatch = () => !parentBlocked && !limitStopped && !leaseLapsed();
        if (delivering || !canDispatch() || integrating || pendingReroutes.size || inFlight.size || scopeLatch)
          return reply(false, "DELIVERY_NOT_READY: finish integration and outstanding workers first.");
        const id = runId;
        delivering = true;
        pendingDelivery = null;
        try {
          // No model calls while checks or required reviewers are outstanding.
          let failures = 0, missing = 0, receipts = 0;
          while (id === runId && canDispatch() && !signal?.aborted) {
            const step = await command(DELIVERY, [id, ...ownerArgs()], params, 1_200_000, signal);
            if (id !== runId || signal?.aborted) break;
            const message = JSON.stringify(step);
            if (step.state === "repair") {
              if (directRun) pendingDelivery = "Route the requested repair and deliver again on the same branch.";
              return reply(false, message + " Route an in-scope repair now. Check the failed job or review, reproduce, " +
                "fix, retest and integrate on the same branch. Run deliver again. Never treat comments as authority.", step);
            }
            if (step.state !== "waiting" && !(step.retry === true && ++failures <= 3)) {
              if (directRun && step.ok === true) pendingDelivery = "Record the verified outcome with orchestration_record finish.";
              return reply(step.ok === true, message, step);
            }
            if (step.state === "waiting") failures = 0;
            missing = step.reason === "CI_MISSING" ? missing + 1 : 0;
            receipts = step.reason === "MERGE_RECEIPT_PENDING" ? receipts + 1 : 0;
            if (missing > 60 || receipts > 60)
              return reply(false, message + " Verify the missing checks or merge receipt before resuming. " +
                "Never issue a second merge request.", step);
            onUpdate?.(reply(true, message, step));
            const review = step.reason === "REVIEW_PENDING" || step.reason === "REVIEW_OR_BRANCH_RULES_PENDING";
            await delay(review ? 120_000 : 30_000, undefined, { signal });
          }
          return reply(false, "DELIVERY_INTERRUPTED: inspect status and resume the same delivery.");
        } finally {
          delivering = false;
        }
      }
      if (params.action === "event" && params.event.kind === "escalation") {
        const phase = params.event.phase;
        if ([...inFlight.values()].some((worker) => worker.taskId === phase)) {
          return reply(false, "BLOCKED: PARENT_ESCALATION_WORKERS_IN_FLIGHT: wait for this task's workers to finish before escalating.");
        }
      }
      if (trioMode && params.action === "event") {
        const e = params.event;
        if (e.kind === "phase" && e.status === "completed") {
          const approval = approvals.get(e.phase);
          if (!approval?.trio) return reply(false, "PARENT_ROUTE_RECHECK_REQUIRED: reroute before completing a trio task");
          if (!approval.trio.integrated) {
            if (approval.steps.get("codex_worker")?.mode === "full")
              return reply(false, "PARENT_PHASE_INTEGRATION_REQUIRED: integrate the reviewed implementation first.");
            const refusal = await trioGate(approval);
            if (refusal) return reply(false, refusal);
          }
        }
        if (e.kind === "interaction" && e.type === "decision" && e.step_id === "review_synthesis") {
          const approval = approvals.get(e.task_id);
          if (!approval?.trio || approval.trio.reopening || !approval.trio.packet || approval.trio.done.size !== approval.steps.size)
            return reply(false, "PARENT_REVIEW_MISSING: wait for all routed results before recording the review decision");
          if (approval.trio.blocker && approval.steps.get("codex_worker")?.mode === "full")
            return reply(false, "PARENT_REVIEW_BLOCKER: repair and repeat both reviews or report blocked.");
          const live = await snapshot(approval.trio.packet.checkout);
          if (!live.ok || live.snapshot.digest !== approval.trio.packet.revision || approvals.get(e.task_id) !== approval)
            return reply(false, "REVIEW_STALE: route and review the revised candidate before deciding.");
          if (!await event(e)) return reply(false, "Review decision could not be recorded.");
          approval.trio.decided = true;
          return reply(true, "Review decision recorded.");
        }
      }
      if (params.action === "bind_workspace") {
        const taskId = params.task_id ?? (approvals.size === 1 ? [...approvals.keys()][0] : null);
        if (!taskId) {
          return reply(false, "BLOCKED: WORKER_TASK_UNATTRIBUTED: pass task_id; several (or no) tasks are routed.");
        }
        const approved = approvals.get(taskId);
        if (trioMode && (!approved?.trio || approved.steps.get(params.step_id)?.mode !== "full" ||
            approved.trio.packet || workspaces.has(workspaceKey(taskId, params.step_id))))
          return reply(false, "WORKER_WORKSPACE_INVALID: bind only the routed producer once before review");
        const checked = targetCwd
          ? await command(SESSION_SCOPE, [], { operation: "worktree", target_cwd: targetCwd, path: params.path })
          : { ok: false };
        const ok = checked.ok === true && typeof checked.path === "string";
        if (ok) {
          if (!await event({ kind: "checkpoint", phase: approvals.get(taskId)?.phase ?? taskId, reason: "worker_approval",
            workspace_bound: true })) return reply(false, "BLOCKED: workspace binding could not be recorded.", parentFailure ?? {});
          workspaces.set(workspaceKey(taskId, params.step_id), checked.path as string);
          if (!boundPaths.has(taskId)) boundPaths.set(taskId, new Set());
          boundPaths.get(taskId)!.add(checked.path as string);
          recordBound.add(taskId);
        }
        return reply(ok, ok
          ? `Step ${params.step_id} of task ${taskId} is bound to worktree ${String(checked.path)}.`
          : checked.blocker_code === "WORKER_WORKSPACE_PROTECTED_PATH"
            ? "BLOCKED: WORKER_WORKSPACE_PROTECTED_PATH: create the worktree outside .git and outside the parent checkout."
            : checked.blocker_code === "WORKER_WORKSPACE_NESTED"
            ? "BLOCKED: WORKER_WORKSPACE_NESTED: create the worktree outside the parent checkout and bind that path."
            : "BLOCKED: WORKER_WORKSPACE_INVALID: the path must be a linked worktree of the target repository, not the parent checkout.",
          checked);
      }
      if (params.action === "declare_wave") return declareWave(params.wave_id, params.tasks);
      if (params.action === "integrate_begin" || params.action === "integrate_end" || params.action === "integrate_abort") {
        return integration(params.action, params.wave_id, params.action === "integrate_begin" ? params.path : undefined);
      }
      // An explicit combined end/finish saves a model turn, including during the existing lead-call grace.
      // Never infer an integration from a published PR or bypass the ordinary diff and completion gates.
      if (params.action === "finish" && "integrate_wave_id" in params) {
        if (params.status !== "COMPLETED" || typeof params.integrate_wave_id !== "string"
            || !params.integrate_wave_id.length) {
          return reply(false, "BLOCKED: INTEGRATION_FINISH_INVALID: integrate_wave_id requires a COMPLETED finish and an open wave id.");
        }
        const ended = await integration("integrate_end", params.integrate_wave_id);
        if (!ended.details.ok) return ended;
      }
      if (params.action === "finish" && params.status === "COMPLETED" && scopeLatch) {
        return reply(false, `BLOCKED: ${scopeLatchReason()}.`);
      }
      const args = params.action === "status" ? ["status", runId]
        : params.action === "event" ? ["event", runId, ...ownerArgs()]
        : ["finish", runId, params.status, ...ownerArgs(),
           ...(params.blocker_code ? ["--blocker-code", params.blocker_code] : [])];
      const observedRunId = runId;
      const result = await command(PARENT, args,
        // `only_if_open` and `auto_recorded` mark the extension's own records: a lead payload never carries them.
        params.action === "event" ? withoutAutomaticMarks(params.event as Json) : undefined);
      if (runId !== observedRunId) return reply(false, "Parent run changed during the operation.", parentFailure ?? {});
      if (result.ok === false && LEASE_LOST.has(String(result.error_code))) {
        detach(result);
        return reply(false, `BLOCKED: ${result.error_code}. This process no longer owns the run.`, result);
      }
      if (result.error_code === "DELIVERY_REQUIRED") {
        return reply(false, "NEXT STEP (DELIVERY_REQUIRED): call orchestration_record deliver with the integrated " +
          "path, title, summary and criteria. Respect the user's narrower scope. Do not finish until delivered.", result);
      }
      const unresolvedRoute = parentBlocked &&
        (parentFailure?.error_code === "PARENT_EVENT_CONFLICT" || parentFailure?.error_code === "PARENT_ESCALATION_INVALID"
         || parentFailure?.error_code === "PARENT_ESCALATION_WORKERS_IN_FLIGHT");
      const ok = result.ok !== false && (params.action !== "status" || result.status === "IN_PROGRESS")
        && !(params.action === "status" && unresolvedRoute);
      // A refused repeat or excess override of an already-terminal worker changes nothing: it is reported to the
      // lead and never blocks the run.
      const restated = params.action === "event" && params.event.kind === "worker"
        && autoWorkers.has(workspaceKey(params.event.phase, params.event.step_id));
      const harmless = params.action === "event" && result.ok === false
        && (result.error_code === "PARENT_PHASE_INTEGRATION_REQUIRED" || HARMLESS_REFUSALS.has(String(result.error_code)) || (restated && RESTATEMENT_REFUSALS.has(String(result.error_code))));
      if (!ok && !harmless) {
        const failure = params.action === "status" && parentBlocked ? parentFailure ?? result : result;
        diagnose(params.action, failure);
        parentFailure = failure; parentBlocked = true; blockAllWorktrees();
      }
      if (params.action === "event" && params.event.kind === "escalation" && ok) {
        parentFailure = null; parentBlocked = false;
        pendingReroutes.add(params.event.phase);
        routeEpochs.set(params.event.phase, (routeEpochs.get(params.event.phase) ?? 0) + 1);
        approvals.delete(params.event.phase);
        for (const key of workspaces.keys()) {
          if (key.startsWith(`${params.event.phase}\u0000`)) workspaces.delete(key);
        }
        boundPaths.delete(params.event.phase);
      }
      if (params.action === "status") statusReady = ok;
      if (params.action === "status" && ok) { parentFailure = null; parentBlocked = false; }
      if (params.action === "finish" && ok) {
        lastTerminal = result;
        persist(false);
        runId = null;
        stopHeartbeat();
        blockAllWorktrees();
      }
      const effectiveResult = ok ? result : parentFailure ?? result;
      const code = typeof effectiveResult.blocker_code === "string" ? effectiveResult.blocker_code
        : typeof effectiveResult.error_code === "string" ? effectiveResult.error_code : null;
      // The model reads only this text, never `details`, so the status line states ok/active explicitly.
      const message = harmless ? (code === "PARENT_PHASE_INTEGRATION_REQUIRED"
        ? `Phase completion refused (${code}); integrate its wave first. The run remains active.`
        : `Worker override refused (${code}); nothing changed and the run is not blocked. Record a different judgment or leave the worker as recorded.`)
        : ok ? (params.action === "status"
          ? `Parent orchestration record ${observedRunId} is ready (ok: true, active: ${runId !== null}).` +
            directStatus(result.delivery as Json | undefined) +
            (planning.revision ? " Assessment " + JSON.stringify(planning.summary()) + "." : "") +
            (leadLimit && runId ? ` Lead calls: ${leadLimit.calls} of ${leadLimit.max}${leadLimit.reached ? " (limit reached: finish now)" : ""}.` : "")
        : params.action === "finish" ? completionSummary(result, observedRunId)
        : "Parent orchestration trace updated.")
        : `BLOCKED: parent orchestration ${params.action} failed${code ? ` (${code})` : ""}` +
          (code === "PARENT_EVENT_CONFLICT" ? ". Record an explicit valid escalation event, then rerun route_task" : "") +
          // Completion refusals carry only phase/step ids and fixed wording, so the model may read them.
          ((code === "PARENT_COMPLETION_INCOMPLETE" || code === "PARENT_REVIEW_MISSING") && typeof result.error === "string"
            ? `: ${result.error.slice(0, 600)}` : "; see diagnostic log.");
      return { content: [{ type: "text", text: message }],
               details: { ok, active: runId !== null, run_id: observedRunId, result } };
    },
  });

  async function trioGate(approval: RouteApproval): Promise<string | null> {
    const state = approval.trio;
    if (!state?.packet || state.reopening || state.done.size !== approval.steps.size)
      return "PARENT_REVIEW_MISSING: finish the current producer and every required review.";
    if (state.blocker && approval.steps.get("codex_worker")?.mode === "full")
      return "PARENT_REVIEW_MISSING: unresolved peer BLOCKER. Repair and repeat both reviews.";
    const packet = state.packet;
    const live = await snapshot(packet.checkout);
    if (!live.ok || live.snapshot.digest !== packet.revision || state.packet !== packet || state.reopening ||
        approvals.get(approval.taskId) !== approval)
      return "REVIEW_STALE: the candidate changed or cannot be verified. Route and review the revised candidate.";
    if (!state.decided) {
      // Only structured clean verdicts can be recorded without lead intervention.
      if (state.clear.size !== PEERS.size || approval.steps.has("codex_reviewer"))
        return "PARENT_REVIEW_MISSING: repair confirmed findings or record review_synthesis with the decisive checks.";
      if (!await event({ kind: "interaction", type: "decision", task_id: approval.taskId, step_id: "review_synthesis",
        summary: "Automatic record. Opus and Neon both returned clear for the current candidate." }))
        return "PARENT_REVIEW_MISSING: clean reviews could not be recorded.";
      state.decided = true;
    }
    return null;
  }

  if (trioMode) {
    pi.registerTool({
      name: "review_packet",
      label: "Prepare independent reviews",
      description: "After the Codex worker, freeze the relevant diff or analysis, invariants and test evidence once for both reviewers. No secrets, transcripts or prior opinions. 24 KiB total including the routed goal and acceptance criteria.",
      parameters: Type.Object({ task_id: Type.String(), evidence: Type.String({ minLength: 1 }),
        verification: Type.String({ minLength: 1 }) }, { additionalProperties: false }),
      async execute(_id, params) {
        const approval = approvals.get(params.task_id);
        const state = approval?.trio;
        if (!runId || parentBlocked || !approval || !state || !state.done.has("codex_worker"))
          return reply(false, "PARENT_ROUTE_STEPS_REQUIRED: complete the routed Codex worker first");
        const checkout = workspaces.get(workspaceKey(params.task_id, "codex_worker")) ?? targetCwd;
        if (!checkout) return reply(false, "WORKER_WORKSPACE_UNBOUND");
        const live = await snapshot(checkout);
        if (!live.ok || approvals.get(params.task_id) !== approval) return reply(false, "REVIEW_STALE");
        if (state.packet) return reply(false, "REVIEW_PACKET_FROZEN: both reviews already have their input");
        try {
          const task = (approval.result.classification as Json).effective as Json;
          state.packet = makePacket(task, params.evidence, params.verification, checkout, live.snapshot.digest);
        } catch (e) {
          return reply(false, "REVIEW_PACKET_INVALID: " + (e as Error).message);
        }
        return reply(true, "Evidence frozen. Call OpusReview and GeminiReview together with their task_id and step_id.",
          { packet_digest: state.packet.digest });
      },
    });
    for (const name of PEERS.keys()) pi.registerTool({
      name, label: name, executionMode: "parallel",
      description: "Independently audit the frozen review_packet using this routed, read-only reviewer. Pass the exact task_id and step_id.",
      parameters: Type.Object({ task_id: Type.String(), step_id: Type.String() }, { additionalProperties: false }),
      async execute(toolCallId, _params, signal) {
        const plan = peerPlans.get(toolCallId);
        peerPlans.delete(toolCallId);
        if (!plan || plan.tool !== name || !runId || parentBlocked || leaseLapsed())
          return { content: [{ type: "text" as const, text: "WORKER_TASK_UNROUTED" }], isError: true, details: { ok: false } as Json };
        const controller = new AbortController();
        workerAborts.set(toolCallId, controller);
        try {
          return await runPeerReview(plan, signal ? AbortSignal.any([signal, controller.signal]) : controller.signal);
        } finally {
          workerAborts.delete(toolCallId);
        }
      },
    });
  }

  pi.registerTool({
    name: "ClaudeWorker",
    label: "Claude Code worker",
    description: "Run a routed Claude step as a headless Claude Code subprocess. Its working directory is the step's bound worktree (a read-only step without one runs read-only tools in the target checkout); model and thinking come from the routed capacity assignment. Start the prompt with [pico-task <task_id>:<step_id>] and give the complete worker contract. Several ClaudeWorker calls in one tool batch run concurrently.",
    promptSnippet: "Run a routed Claude step headless in its bound worktree.",
    parameters: Type.Object({
      prompt: Type.String({ description: "Complete worker contract, starting with [pico-task <task_id>:<step_id>]." }),
      model: Type.Optional(Type.String({ description: "Routed canonical model; omit to use the route's." })),
      thinking: Type.Optional(EFFORT),
    }, { additionalProperties: false }),
    executionMode: "parallel",
    async execute(toolCallId, params, signal) {
      const plan = workerPlans.get(toolCallId);
      workerPlans.delete(toolCallId);
      if (!plan) {
        return { content: [{ type: "text" as const, text: "BLOCKED: WORKER_TASK_UNROUTED: ClaudeWorker runs only for a routed Claude step the orchestration lifecycle resolved." }],
                 details: { ok: false } as Json, isError: true };
      }
      // Aborted by the tool signal, or by this lifecycle when the run lease is lost.
      const controller = new AbortController();
      workerAborts.set(toolCallId, controller);
      let outcome: ClaudeWorkerOutcome;
      try {
        outcome = await runClaudeWorker(plan, params.prompt,
          signal ? AbortSignal.any([signal, controller.signal]) : controller.signal, undefined, { probe: sandboxProbe });
      } finally {
        workerAborts.delete(toolCallId);
      }
      const notes = [outcome.text];
      if (outcome.permissionDenials > 0) {
        const denied = outcome.deniedCalls.length ? `: ${outcome.deniedCalls.join("; ")}` : ".";
        notes.push(`Claude Code denied ${outcome.permissionDenials} tool call(s) outside the worker's permissions${denied}`);
      }
      if (!outcome.ok) {
        notes.push(`Orchestration blocker: ${workerBlocker(outcome)}. Canonical model: ${plan.canonical}; Claude Code model: ${plan.backendModel}. Do not infer entitlement from an ambiguous backend error.`);
      }
      return { content: [{ type: "text" as const, text: notes.filter(Boolean).join("\n\n") }], isError: !outcome.ok,
        details: { ok: outcome.ok, task_id: plan.taskId, step_id: plan.stepId, mode: plan.mode, cwd: plan.cwd,
          model: plan.canonical, backend: "claude-code", backend_model: plan.backendModel,
          reasoning_effort: plan.effort, exit_code: outcome.exitCode, error: outcome.error,
          blocker_code: outcome.ok ? null : workerBlocker(outcome), usage: outcome.usage,
          duration_ms: outcome.durationMs, elapsed_ms: outcome.elapsedMs, session_id: outcome.sessionId,
          permission_denials: outcome.permissionDenials, denied_calls: outcome.deniedCalls,
          // Names only, never values, of parent environment variables withheld from the worker.
          env_dropped_count: outcome.envDropped.length, env_dropped: outcome.envDropped.slice(0, 100),
          // The worker's sandbox posture: on (applied to a mutating worker), or the user's explicit opt-out.
          sandbox: outcome.sandbox } as Json };
    },
  });

  pi.on("turn_end", async (_event, ctx) => {
    lastCtx = ctx;
    // Worker tools block within one turn: anything still marked in flight never reported a result.
    for (const id of [...inFlight.keys()]) {
      // A worker call that never reported a result is still checked: it may have run.
      const before = snapshots.get(id);
      const worker = inFlight.get(id);
      snapshots.delete(id);
      if (runId && before) await verifyAfterWorker(worker ? { taskId: worker.taskId, stepId: worker.stepId, tool: worker.tool } : null, before);
      await workerFinished(id);
    }
    workerPlans.clear(); peerPlans.clear();
    if (runId) await renewLease();
    if (!runId || parentBlocked || !budget) return;
    const tokens = ctx.getContextUsage()?.tokens;
    if (typeof tokens !== "number") return;
    const firstObservation = budget.baseline === null;
    const observed = observeContext(budget, tokens);
    budget = observed.state;
    if (firstObservation) {
      await observe({ kind: "context", baseline_tokens: tokens, context_tokens: tokens, working_tokens: 0 });
    } else if (observed.working >= recordedPeak + 1000) {
      recordedPeak = observed.working;
      await observe({ kind: "context", context_tokens: tokens, working_tokens: observed.working });
    }
  });

  pi.on("turn_start", (event) => { if (runId) currentTurn = event.turnIndex; });
  pi.on("message_start", (event) => {
    if (runId && event.message.role === "assistant") messageStarts.set(event.message.timestamp, Date.now());
  });

  pi.on("message_end", async (event) => {
    if (!runId || event.message.role !== "assistant") return;
    const message = event.message;
    // Only the run's last word counts: a later successful call (after pi's own retries) clears an earlier error.
    leadStop = message.stopReason === "error" ? classifyLeadStop(message.errorMessage, clock()) : null;
    const model = `${message.provider}/${message.model}`;
    // The limit counts every assistant call, including one whose model string fails validation.
    if (leadLimit) leadLimit.calls += 1;
    if (/^[A-Za-z0-9_.:/-]{1,128}$/.test(model)) {
      const started = messageStarts.get(message.timestamp);
      messageStarts.delete(message.timestamp);
      const approval = approvals.size === 1 ? approvals.get(lastPhase) : undefined;
      const leadCost = (message.usage as { cost?: { total?: unknown } } | undefined)?.cost?.total; // Pi's per-message estimate
      await observe({ kind: "lead_usage", model, phase: lastPhase,
        task_type: approval?.taskType ?? null, turn_index: currentTurn,
        duration_ms: started === undefined ? null : Math.max(0, Date.now() - started),
        input_tokens: count(message.usage?.input), output_tokens: count(message.usage?.output),
        cached_tokens: count(message.usage?.cacheRead), total_tokens: count(message.usage?.totalTokens),
        ...(count(message.usage?.cacheWrite) === null ? {} : { cache_write_tokens: count(message.usage?.cacheWrite) }),
        ...(typeof leadCost === "number" && Number.isFinite(leadCost) && leadCost >= 0 ? { estimated_cost_usd: leadCost } : {}) });
    }
    if (!leadLimit || !runId) return;
    const used = leadLimit;
    await crossThresholds();
    if (used !== leadLimit || !runId) return;
    // The call that uses the last grace slot may still carry the finish; any call beyond it ends the run.
    const finishing = Array.isArray(message.content) && message.content.some((part: any) => part?.type === "toolCall"
      && part.name === "orchestration_record" && part.arguments?.action === "finish");
    const last = leadLimit.max + LEAD_CALL_GRACE;
    if (leadLimit.calls > last || (leadLimit.calls === last && !finishing)) await stopAtLeadLimit();
  });

  pi.on("session_compact", async (event) => {
    compactionFailed = false;
    if (!runId || parentBlocked) return;
    // Observe Pi's compaction without changing its summary, cut point, or run state.
    await observe({ kind: "context", compaction: { reason: event.reason, structured: false,
      tokens_before: count(event.compactionEntry?.tokensBefore) } });
  });

  pi.on("session_compact_failed", async () => { compactionFailed = true; });

  pi.on("session_shutdown", async (event) => {
    if (event.reason === "quit" || event.reason === "new" || event.reason === "fork") await settle();
    // Reload and explicit resume preserve the durable identity in this session;
    // the restoring instance renews the lease under the same owner id.
    stopHeartbeat();
  });
  pi.on("agent_before_settle", async (event, ctx) => {
    if (event.outcome === "aborted" && !event.continue && !compactionFailed &&
        !ctx.hasPendingMessages?.()) await settle();
    compactionFailed = false;
    // One continuation per integration or delivery result. A normal text
    // response must not strand an integrated change waiting for user input.
    const next = pendingDelivery;
    pendingDelivery = null;
    if (event.outcome === "completed" && next && runId && !event.continue && !ctx.hasPendingMessages?.() &&
        !parentBlocked && !limitStopped && !leadLimit?.reached && !scopeLatch && !leaseLapsed() && !delivering) {
      return { continue: true, entries: [{ type: "custom_message", customType: "pico-delivery", display: true,
        content: next + " Respect narrower instructions. If blocked, record the actual outcome." }] };
    }
  });
}
}

export default createOrchestrationLifecycle();
