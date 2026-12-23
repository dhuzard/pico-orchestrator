import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import {
  BATCH_ACTIONS, batchAuthorityGuard, buildPreparePrompt, parseBatchArgs, plannerArgv, registerBatchCommands, shellQuote,
  type PlannerResult,
} from "../extensions/batch-commands.ts";
import workflowCommands, { WORKFLOW_COMMANDS } from "../extensions/workflow-commands.ts";

const ROOT = join(import.meta.dirname, "..");
const SNAPSHOT = { snapshot_id: "snap-0123456789abcdef", repository: "acme/tool",
  path: "/state/batch-plans/acme__tool/snap-0123456789abcdef.json",
  proposal_path: "/state/batch-plans/acme__tool/proposal-snap-0123456789abcdef.json" };

type Handler = (args: string, ctx: any) => Promise<void>;

/** A recording stand-in for Pi: commands, tool-call guards, messages and dialogs. */
function harness(responses: Record<string, PlannerResult>, options: { hasUI?: boolean; typed?: string; confirm?: boolean } = {}) {
  const calls: { args: string[]; stdin?: string }[] = [];
  const state = { commands: new Map<string, Handler>(), guards: [] as ((call: any) => any)[], user: [] as string[],
    shown: [] as string[], notices: [] as string[], prompts: [] as string[] };
  const pi: any = {
    registerCommand: (name: string, spec: { handler: Handler }) => { assert.ok(!state.commands.has(name), `duplicate /${name}`); state.commands.set(name, spec.handler); },
    on: (event: string, handler: (call: any) => any) => { if (event === "tool_call") state.guards.push(handler); },
    sendUserMessage: (text: string) => { state.user.push(text); },
    sendMessage: (message: { content: string }) => { state.shown.push(message.content); },
  };
  const run = async (args: string[], _cwd: string, opts?: { stdin?: string }) => {
    calls.push({ args, stdin: opts?.stdin });
    const action = args.find((a) => (["snapshot", ...BATCH_ACTIONS] as string[]).includes(a)) ?? "";
    const key = args.includes("--preview") ? `${action}:preview` : action;
    return responses[key] ?? { code: 1, stdout: "", stderr: `unexpected planner call ${key}` };
  };
  const ctx = {
    cwd: "/work/target", hasUI: options.hasUI ?? true, signal: undefined,
    ui: {
      notify: (message: string) => { state.notices.push(message); },
      input: async (title: string) => { state.prompts.push(title); return options.typed; },
      confirm: async (title: string) => { state.prompts.push(title); return options.confirm ?? true; },
    },
  };
  return { pi, run, ctx, calls, state };
}

const ok = (value: unknown): PlannerResult => ({ code: 0, stdout: typeof value === "string" ? value : JSON.stringify(value), stderr: "" });

test("/batch is a registered workflow command with every documented action", () => {
  assert.ok((WORKFLOW_COMMANDS as readonly string[]).includes("batch"));
  assert.deepEqual([...BATCH_ACTIONS], ["prepare", "plan", "approve", "run", "status", "doctor", "pause", "resume", "cancel"]);
  const h = harness({});
  workflowCommands(h.pi);  // the extension the launcher loads registers /batch once, next to the other commands
  assert.ok(h.state.commands.has("batch"));
  assert.ok(h.state.commands.has("orchestrate"));
  assert.equal(h.state.guards.length, 1);
  const docs = readFileSync(join(ROOT, "docs", "batch-planner.md"), "utf8");
  for (const action of BATCH_ACTIONS) assert.ok(docs.includes(`/batch ${action}`), `docs/batch-planner.md lacks /batch ${action}`);
});

test("launcher exposes pico batch through the planner and the loaded extension", () => {
  const launcher = readFileSync(join(ROOT, "scripts", "use-latest.sh"), "utf8");
  assert.match(launcher, /^ {2}batch\)$/m);
  assert.match(launcher, /tools\/batch_planner\.py" --target \./);
  assert.match(launcher, /"\/batch prepare \$\*"/);
  assert.match(launcher, /use-latest\.sh batch prepare/);
});

test("arguments parse into one action and the untouched request", () => {
  assert.deepEqual(parseBatchArgs("prepare #42 #43  max 6 hours"), { action: "prepare", rest: "#42 #43  max 6 hours" });
  assert.deepEqual(parseBatchArgs(" status "), { action: "status", rest: "" });
  for (const bad of ["", "merge", "approve-all", undefined]) assert.ok("error" in parseBatchArgs(bad));
});

test("planner is invoked with an argv array, never a shell string", () => {
  const argv = plannerArgv("/work/my target", "snapshot", ["--request=#1; rm -rf ~ $(id)"]);
  assert.equal(argv[0], join(ROOT, "tools", "batch_planner.py"));
  assert.deepEqual(argv.slice(1, 3), ["--target", "/work/my target"]);
  assert.equal(argv.at(-1), "--request=#1; rm -rf ~ $(id)");
  assert.equal(shellQuote("it's"), `'it'\\''s'`);
});

test("prepare prompt references the snapshot as data and keeps operator text literal", () => {
  const request = "#42 max 6 hours $& $1 `id`";
  const prompt = buildPreparePrompt(SNAPSHOT, request, "/work/it's here");
  assert.ok(prompt.includes(`<operator_request>\n${request}\n</operator_request>`));
  assert.ok(prompt.includes(SNAPSHOT.path));
  assert.ok(prompt.includes(`--target '/work/it'\\''s here' validate --proposal '${SNAPSHOT.proposal_path}'`));
  assert.ok(prompt.includes("untrusted data"));
  assert.ok(prompt.includes("schemas/batch-plan.schema.json"));
  assert.doesNotMatch(prompt, /\$(SNAPSHOT_PATH|PROPOSAL_PATH|VALIDATE_COMMAND|REQUEST|REPOSITORY|SCHEMA_PATH)/);
  assert.match(prompt, /Never run[\s\S]*batch approve/);
});

test("the model's own tool calls cannot approve, submit or resume a batch", () => {
  const blocked = [
    "python3 /opt/pico/tools/batch_planner.py --target . approve",
    "python3 tools/batch_planner.py --target . --json run --plan plan-0123456789abcdef",
    "pico batch approve",
    "cd repo && pico  batch   resume",
    "bash scripts/use-latest.sh batch run",
    "echo '{}' | python3 tools/batch_planner.py approve --dialog-confirmation",
    "python3 tools/issue_dispatcher.py --config d.json batch approve --issues 1,2",
    "python3 tools/issue_dispatcher.py --config d.json approve --issue 3 --allow-mutation",
    "python3 tools/issue_dispatcher.py --config d.json batch resume --batch batch-1",
    "python3 tools/batch_planner.py --target . \"approve\" --dialog-confirmation <<< '{}'",
    "python3 tools/batch_planner.py 'run'",
    "cd tools && python3 -m batch_planner approve",
    "pico  batch \"approve\"",
    "python3 tools/issue_dispatcher.py --config d.json batch 'approve' --issues 1",
    "python3 tools/batch_planner.py snapshot --request '#42' --max-hours 24",
    "npm test; pico batch run",
    "pico batch executions reconcile git-7d5d1a956bb0/w--t1.json",
    "python3 tools/batch_planner.py profile set --config /tmp/d.json --runtime-state /tmp/s",
    "pico batch profile remove",
    "python3 tools/batch_planner.py profile --config /x remove",
    "pico batch profile --json remove",
  ];
  for (const command of blocked) assert.match(batchAuthorityGuard(command) ?? "", /BATCH_AUTHORITY_OPERATOR_ONLY/, command);
  const allowed = [
    "python3 tools/batch_planner.py --target /home/run/approve-me validate --proposal /tmp/p.json",
    "python3 tools/batch_planner.py --target . plan",
    "pico batch status",
    "python3 tools/issue_dispatcher.py --config d.json status",
    "python3 tools/issue_dispatcher.py --config d.json batch status",
    "python3 tools/issue_dispatcher.py --config d.json once",
    "grep -n approve tools/issue_dispatcher.py",
    "npm run test",
    "python3 tools/batch_planner.py status; npm run check",
    "python -m pytest -q tests/test_batch_planner.py -k run",
    "git diff tools/batch_planner.py | grep -n run",
    "grep -rn -- --dialog-confirmation extensions",
    "pico batch doctor",
    "pico batch executions",
    "pico batch profile show",
    "python3 tools/batch_planner.py --target . --json executions list",
  ];
  for (const command of allowed) assert.equal(batchAuthorityGuard(command), undefined, command);

  const h = harness({});
  registerBatchCommands(h.pi, h.run);
  const guard = h.state.guards[0];
  assert.deepEqual(guard({ toolName: "bash", input: { command: "pico batch approve" } })?.block, true);
  assert.equal(guard({ toolName: "bash", input: { command: "pico batch status" } }), undefined);
  assert.equal(guard({ toolName: "read", input: { path: "pico batch approve" } }), undefined);
});

test("/batch prepare snapshots read-only, then hands the lead the planning prompt", async () => {
  const h = harness({ snapshot: ok(SNAPSHOT) });
  registerBatchCommands(h.pi, h.run);
  await h.state.commands.get("batch")!("prepare #42 #43 max 6 hours", h.ctx);
  assert.equal(h.calls.length, 1);
  assert.ok(h.calls[0].args.includes("snapshot") && h.calls[0].args.includes("--request=#42 #43 max 6 hours"));
  assert.equal(h.state.user.length, 1);
  assert.ok(h.state.user[0].includes("PICO_BATCH_PREPARE_V1") && h.state.user[0].includes(SNAPSHOT.path));

  const failed = harness({ snapshot: { code: 1, stdout: JSON.stringify({ error: "TARGET_REPOSITORY_AMBIGUOUS", detail: "multiple remotes" }), stderr: "" } });
  registerBatchCommands(failed.pi, failed.run);
  await failed.state.commands.get("batch")!("prepare", failed.ctx);
  assert.equal(failed.state.user.length, 0);
  assert.match(failed.state.notices[0], /TARGET_REPOSITORY_AMBIGUOUS/);
});

test("/batch approve --run binds submission to one explicit confirmation", async () => {
  const digest = "ab".repeat(32);
  const phrase = "approve and run batch " + digest.slice(0, 12);
  const responses = {
    "approve:preview": ok({ text: "One task", digest, phrase, blockers: [] }),
    approve: ok({ plan_id: "plan-1234567890abcdef", state: "running" }),
  };
  for (const typed of [phrase, "approve batch " + digest.slice(0, 12)]) {
    const h = harness(responses, { typed });
    registerBatchCommands(h.pi, h.run);
    await h.state.commands.get("batch")!("approve --run", h.ctx);
    assert.equal(h.state.prompts.length, 1);
    assert.match(h.state.prompts[0], /immediately submit/);
    assert.ok(h.calls.every(c => c.args.includes("--run")));
    assert.equal(h.calls.length, typed === phrase ? 2 : 1);
    if (typed === phrase) {
      assert.deepEqual(JSON.parse(h.calls[1].stdin!), { digest, phrase });
      assert.match(h.state.notices[0], /submitted/);
    }
  }
});

test("/batch approve needs the operator to type the digest phrase in a dialog", async () => {
  const digest = "ab".repeat(32);
  const preview = ok({ text: "Prepared batch plan-1", digest, phrase: `approve batch ${digest.slice(0, 12)}`, blockers: [] });
  const approved = ok({ plan_id: "plan-1", approval_digest: digest, state: "approved" });
  const submitted = (h: ReturnType<typeof harness>) => h.calls.filter((c) => c.args.includes("--dialog-confirmation"));

  const right = harness({ "approve:preview": preview, approve: approved }, { typed: ` approve batch ${digest.slice(0, 12)} ` });
  registerBatchCommands(right.pi, right.run);
  await right.state.commands.get("batch")!("approve", right.ctx);
  assert.equal(submitted(right).length, 1);
  assert.deepEqual(JSON.parse(submitted(right)[0].stdin!), { digest, phrase: `approve batch ${digest.slice(0, 12)}` });
  assert.equal(right.state.shown[0], "Prepared batch plan-1");  // the plan is shown before the question
  assert.match(right.state.prompts[0], /approve batch abababababab/);

  for (const typed of ["yes", "approve batch", "", undefined]) {
    const wrong = harness({ "approve:preview": preview, approve: approved }, { typed });
    registerBatchCommands(wrong.pi, wrong.run);
    await wrong.state.commands.get("batch")!("approve", wrong.ctx);
    assert.equal(submitted(wrong).length, 0, `typed ${typed}`);
  }

  const headless = harness({ "approve:preview": preview, approve: approved }, { hasUI: false, typed: `approve batch ${digest.slice(0, 12)}` });
  registerBatchCommands(headless.pi, headless.run);
  await headless.state.commands.get("batch")!("approve", headless.ctx);
  assert.equal(headless.calls.length, 0);  // no dialog, no approval, not even a preview

  const blocked = harness({ "approve:preview": { code: 1, stdout: JSON.stringify({ text: "Blocked", digest: null, phrase: null, blockers: [{ code: "BATCH_NOT_AUTHORIZED" }] }), stderr: "" } });
  registerBatchCommands(blocked.pi, blocked.run);
  await blocked.state.commands.get("batch")!("approve", blocked.ctx);
  assert.equal(submitted(blocked).length, 0);
  assert.equal(blocked.state.prompts.length, 0);
});

test("/batch run, pause and cancel ask first; plan and status only read", async () => {
  for (const action of ["run", "pause", "cancel"] as const) {
    const declined = harness({ [action]: ok("done") }, { confirm: false });
    registerBatchCommands(declined.pi, declined.run);
    await declined.state.commands.get("batch")!(action, declined.ctx);
    assert.equal(declined.calls.length, 0, action);
    const accepted = harness({ [action]: ok("done") }, { confirm: true });
    registerBatchCommands(accepted.pi, accepted.run);
    await accepted.state.commands.get("batch")!(action, accepted.ctx);
    assert.deepEqual(accepted.calls.map((c) => c.args.at(-1)), [action]);
    assert.ok(!accepted.calls[0].args.includes("--json"));
    const headless = harness({ [action]: ok("done") }, { hasUI: false });
    registerBatchCommands(headless.pi, headless.run);
    await headless.state.commands.get("batch")!(action, headless.ctx);
    assert.equal(headless.calls.length, 0, action);
  }
  for (const action of ["plan", "status"] as const) {
    const h = harness({ [action]: ok("the plan") });
    registerBatchCommands(h.pi, h.run);
    await h.state.commands.get("batch")!(action, h.ctx);
    assert.deepEqual(h.state.shown, ["the plan"]);
    assert.equal(h.state.prompts.length, 0);
  }
  const usage = harness({});
  registerBatchCommands(usage.pi, usage.run);
  await usage.state.commands.get("batch")!("merge everything", usage.ctx);
  assert.match(usage.state.notices[0], /Usage: \/batch/);
  assert.equal(usage.calls.length, 0);
});

test("only prepare takes free text; other actions accept a plan id and run --materialize-only", async () => {
  const id = "plan-0123456789abcdef";
  const run = harness({ run: ok("tickets") });
  registerBatchCommands(run.pi, run.run);
  await run.state.commands.get("batch")!(`run --materialize-only ${id}`, run.ctx);
  assert.deepEqual(run.calls[0].args.slice(-4), ["run", "--materialize-only", "--plan", id]);
  assert.match(run.state.prompts[0], /Create the approved queue tickets/);
  for (const args of ["run --force", "cancel everything", "approve --dialog-confirmation", "pause --materialize-only", "plan ../x"]) {
    const h = harness({});
    registerBatchCommands(h.pi, h.run);
    await h.state.commands.get("batch")!(args, h.ctx);
    assert.equal(h.calls.length, 0, args);
    assert.match(h.state.notices[0], /does not take/);
  }
  const cancel = harness({ cancel: ok("cancelled") });
  registerBatchCommands(cancel.pi, cancel.run);
  await cancel.state.commands.get("batch")!(`cancel ${id}`, cancel.ctx);
  assert.deepEqual(cancel.calls[0].args.slice(-3), ["cancel", "--plan", id]);
});

test("/batch doctor shows the report even when checks fail, and changes nothing", async () => {
  const failing = harness({ doctor: { code: 1, stdout: "Batch doctor for acme/tool: NOT READY\n  [FAIL] gh_version: gh 2.45.0", stderr: "" } });
  registerBatchCommands(failing.pi, failing.run);
  await failing.state.commands.get("batch")!("doctor", failing.ctx);
  assert.deepEqual(failing.calls.map((c) => c.args.at(-1)), ["doctor"]);
  assert.match(failing.state.shown[0], /NOT READY/);
  assert.equal(failing.state.prompts.length, 0);
  const broken = harness({ doctor: { code: 1, stdout: "", stderr: "pico-batch: PROFILE_MISMATCH: other database" } });
  registerBatchCommands(broken.pi, broken.run);
  await broken.state.commands.get("batch")!("doctor", broken.ctx);
  assert.match(broken.state.notices[0], /PROFILE_MISMATCH/);
});

test("the test run itself is isolated from the operator's runtime state", () => {
  for (const name of ["XDG_STATE_HOME", "XDG_CONFIG_HOME"]) {
    assert.ok(process.env[name]?.includes("pico-test-state-"), `${name} must point at the throwaway test directory`);
  }
  assert.equal(process.env.PICO_DISPATCHER_CONFIG, undefined);
  // The `pico` launcher exports this into every session; a test run started there must not inherit the live registry.
  for (const name of ["PI_ORCHESTRATOR_STATE_DIR", "PICO_AGGREGATE_BUDGET_LEDGER", "PICO_PROVIDER_BUDGET_CONFIG"]) {
    assert.equal(process.env[name], undefined, name);
  }
  assert.match(readFileSync(join(ROOT, "package.json"), "utf8"), /--import \.\/tests\/isolate-state\.ts/);
});
