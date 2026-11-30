/**
 * /batch: the native PICO command for the backlog-to-batch planner (#132).
 *
 * A thin command layer. Reading GitHub, validating a proposal, the approval
 * record, queue tickets and the hand-over to the existing batch engine all live
 * in tools/batch_planner.py. This file only: runs that tool, hands the planning
 * prompt to the session lead for `/batch prepare`, collects the operator's
 * typed confirmation in a Pi dialog for `/batch approve` and `/batch resume`,
 * and refuses the model's own tool calls to the authorizing entry points.
 *
 * Slash commands are typed by the person at the terminal; the model cannot
 * invoke them. That, and the tool-call guard below, is the confirmation's trust
 * boundary inside Pi. It is not an OS sandbox.
 */
import { spawn } from "node:child_process";
import { dirname, join } from "node:path";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PLANNER = join(ROOT, "tools", "batch_planner.py");
const PREPARE_PROMPT = join(ROOT, "prompts", "batch-prepare.md");
const MAX_OUTPUT = 512 * 1024;

export const BATCH_ACTIONS = ["prepare", "plan", "approve", "run", "status", "pause", "resume", "cancel"] as const;
export type BatchAction = typeof BATCH_ACTIONS[number];
export const BATCH_USAGE = `Usage: /batch ${BATCH_ACTIONS.join("|")} [request]`;

export interface PlannerResult { code: number | null; stdout: string; stderr: string }
export type PlannerRunner = (args: string[], cwd: string, options?: { stdin?: string; signal?: AbortSignal }) => Promise<PlannerResult>;

type CommandContext = Parameters<Parameters<ExtensionAPI["registerCommand"]>[1]["handler"]>[1];

export function parseBatchArgs(args: string | undefined): { action: BatchAction; rest: string } | { error: string } {
  const text = (typeof args === "string" ? args : "").trim();
  const [first = "", ...others] = text.split(/\s+/);
  if (!(BATCH_ACTIONS as readonly string[]).includes(first)) return { error: BATCH_USAGE };
  return { action: first as BatchAction, rest: text.slice(first.length).trim() };
}

/** POSIX single-quote a value for the one command line shown to the lead. */
export function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/** Arguments for tools/batch_planner.py; always an argv array, never a shell string. */
export function plannerArgv(cwd: string, action: string, extra: string[] = []): string[] {
  const repo = process.env.PI_TARGET_REPOSITORY;
  return [PLANNER, "--target", cwd, ...(repo ? ["--repo", repo] : []), "--json", action, ...extra];
}

export interface SnapshotBrief { snapshot_id: string; repository: string; path: string; proposal_path: string }

/** The planning prompt. Issue content is never inlined: the lead reads it from the snapshot file as data. */
export function buildPreparePrompt(snapshot: SnapshotBrief, request: string, cwd: string, promptPath = PREPARE_PROMPT): string {
  const template = readFileSync(promptPath, "utf8").replace(/^---[\s\S]*?---\s*/, "");
  const validate = ["python3", shellQuote(PLANNER), "--target", shellQuote(cwd),
    ...(process.env.PI_TARGET_REPOSITORY ? ["--repo", shellQuote(process.env.PI_TARGET_REPOSITORY)] : []),
    "validate", "--proposal", shellQuote(snapshot.proposal_path)].join(" ");
  const values: Record<string, string> = {
    REPOSITORY: snapshot.repository,
    REQUEST: request || "(no constraints given: propose a small, coherent batch of clearly ready issues)",
    SNAPSHOT_PATH: snapshot.path,
    PROPOSAL_PATH: snapshot.proposal_path,
    VALIDATE_COMMAND: validate,
    SCHEMA_PATH: join(ROOT, "schemas", "batch-plan.schema.json"),
    AMBIGUITY_DOC: join(ROOT, "docs", "ambiguity.md"),
  };
  // A replacer function keeps `$&` and friends in operator text literal.
  return template.replace(/\$([A-Z_]+)/g, (whole, name: string) => (name in values ? values[name] : whole));
}

const AUTHORIZING = /(?:^|\s)(?:approve|run|resume)(?=\s|$)/;

/**
 * Why a model tool call may not run this shell command, or undefined.
 * Approving, submitting and resuming a batch belong to the operator.
 */
export function batchAuthorityGuard(command: string): string | undefined {
  if (command.includes("--dialog-confirmation")) {
    return "BATCH_AUTHORITY_OPERATOR_ONLY: the batch confirmation channel is reserved for the operator's /batch dialog";
  }
  const planner = /batch_planner\.py|\bpico\s+batch\b|use-latest\.sh\s+batch\b/.exec(command);
  const dispatcher = /issue_dispatcher\.py/.exec(command);
  const entry = planner ?? dispatcher;
  if (!entry) return undefined;
  const tail = command.slice(entry.index + entry[0].length);
  const authorizing = dispatcher && !planner ? /(?:^|\s)(?:approve|resume)(?=\s|$)/ : AUTHORIZING;
  if (authorizing.test(tail)) {
    return "BATCH_AUTHORITY_OPERATOR_ONLY: approving, submitting or resuming a batch is the operator's action " +
      "(/batch approve, /batch run, /batch resume, or the terminal); a model cannot confirm its own plan";
  }
  return undefined;
}

export const runPlanner: PlannerRunner = (args, cwd, options = {}) => new Promise((resolve) => {
  const child = spawn(process.env.PI_ROUTER_PYTHON ?? "python3", args,
    { cwd, signal: options.signal, stdio: [options.stdin === undefined ? "ignore" : "pipe", "pipe", "pipe"] });
  let stdout = "", stderr = "";
  const add = (current: string, chunk: Buffer) => (current.length < MAX_OUTPUT ? current + chunk.toString("utf8") : current);
  child.stdout!.on("data", (b: Buffer) => { stdout = add(stdout, b); });
  child.stderr!.on("data", (b: Buffer) => { stderr = add(stderr, b); });
  child.on("error", (e: Error) => { stderr += e.message; });
  child.on("close", (code) => resolve({ code, stdout, stderr }));
  if (options.stdin !== undefined) child.stdin!.end(options.stdin);
});

function parse(result: PlannerResult): Record<string, unknown> | undefined {
  try {
    const value = JSON.parse(result.stdout);
    return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
  } catch {
    return undefined;
  }
}

function failure(result: PlannerResult): string {
  const data = parse(result);
  if (data && typeof data.error === "string") return `${data.error}: ${String(data.detail ?? "")}`;
  return result.stderr.trim() || `batch planner exited with ${result.code ?? "an error"}`;
}

export function registerBatchCommands(pi: ExtensionAPI, run: PlannerRunner = runPlanner): void {
  const show = (text: string) => pi.sendMessage({ customType: "pico-batch", content: text, display: true });

  /** Run one planner action and show its human-readable rendering. */
  async function report(ctx: CommandContext, action: string, extra: string[] = []): Promise<boolean> {
    const argv = plannerArgv(ctx.cwd, action, extra).filter((x) => x !== "--json");
    const result = await run(argv, ctx.cwd, { signal: ctx.signal });
    if (result.code !== 0) {
      ctx.ui.notify(`/batch ${action} failed: ${failure(result)}`.slice(0, 600), "error");
      return false;
    }
    show(result.stdout.trim());
    return true;
  }

  /** Preview, typed digest phrase in a Pi dialog, then the action with that exact confirmation. */
  async function confirmed(ctx: CommandContext, action: "approve" | "resume"): Promise<void> {
    if (!ctx.hasUI) {
      ctx.ui.notify(`/batch ${action} needs an interactive session: the operator types the confirmation`, "error");
      return;
    }
    const preview = await run(plannerArgv(ctx.cwd, action, ["--preview"]), ctx.cwd, { signal: ctx.signal });
    const data = parse(preview);
    if (data && typeof data.text === "string") show(data.text);
    if (preview.code !== 0 || !data || typeof data.digest !== "string" || typeof data.phrase !== "string") {
      ctx.ui.notify(`/batch ${action}: nothing to confirm. ${data && Array.isArray(data.blockers) && data.blockers.length
        ? "The plan is blocked; see the plan above." : failure(preview)}`.slice(0, 600), "error");
      return;
    }
    const typed = await ctx.ui.input(`Type '${data.phrase}' to ${action === "approve" ? "authorize this exact batch" : "resume this batch"}`);
    if ((typed ?? "").trim() !== data.phrase) {
      ctx.ui.notify(`/batch ${action} cancelled: the confirmation was not typed`, "info");
      return;
    }
    const result = await run(plannerArgv(ctx.cwd, action, ["--dialog-confirmation"]), ctx.cwd,
      { signal: ctx.signal, stdin: JSON.stringify({ digest: data.digest, phrase: typed!.trim() }) + "\n" });
    if (result.code !== 0) {
      ctx.ui.notify(`/batch ${action} refused: ${failure(result)}`.slice(0, 600), "error");
      return;
    }
    ctx.ui.notify(action === "approve" ? "Batch approved. Submit it with /batch run." : "Batch resumed.", "info");
    show(JSON.stringify(parse(result) ?? {}, null, 2));
  }

  pi.registerCommand("batch", {
    description: "Prepare, review, authorize and follow a delivery batch built from GitHub issues",
    handler: async (args, ctx) => {
      try {
        const parsed = parseBatchArgs(args);
        if ("error" in parsed) { ctx.ui.notify(parsed.error, "error"); return; }
        const { action, rest } = parsed;
        if (action === "prepare") {
          const result = await run(plannerArgv(ctx.cwd, "snapshot", [`--request=${rest}`]), ctx.cwd, { signal: ctx.signal });
          const data = parse(result);
          if (result.code !== 0 || !data || typeof data.path !== "string" || typeof data.proposal_path !== "string"
              || typeof data.repository !== "string" || typeof data.snapshot_id !== "string") {
            ctx.ui.notify(`/batch prepare failed: ${failure(result)}`.slice(0, 600), "error");
            return;
          }
          ctx.ui.notify(`Read-only snapshot ${data.snapshot_id} of ${data.repository}; preparing a proposal`, "info");
          pi.sendUserMessage(buildPreparePrompt(data as unknown as SnapshotBrief, rest, ctx.cwd),
            { deliverAs: "followUp", expandPromptTemplates: false });
        } else if (action === "plan" || action === "status") {
          await report(ctx, action);
        } else if (action === "approve" || action === "resume") {
          await confirmed(ctx, action);
        } else {
          if (!ctx.hasUI) { ctx.ui.notify(`/batch ${action} needs an interactive session`, "error"); return; }
          const question = {
            run: ["Submit the approved batch?", "Creates the approved queue tickets and hands the batch to the dispatcher. Only the plan you approved can be submitted."],
            pause: ["Pause the batch?", "No new launch, mark-ready or merge until it is resumed. A running execution is not killed."],
            cancel: ["Cancel the batch?", "Final. A running execution is not killed; queue tickets stay open."],
          }[action];
          if (!await ctx.ui.confirm(question[0], question[1])) { ctx.ui.notify(`/batch ${action} aborted`, "info"); return; }
          await report(ctx, action);
        }
      } catch (error) {
        ctx.ui.notify(`/batch failed: ${(error as Error).message}`, "error");
      }
    },
  });

  pi.on("tool_call", (call) => {
    const command = (call.toolName === "bash" || call.toolName === "powershell") && typeof call.input.command === "string"
      ? call.input.command : undefined;
    const reason = command === undefined ? undefined : batchAuthorityGuard(command);
    return reason ? { block: true, reason } : undefined;
  });
}
