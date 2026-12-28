import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, readdirSync, mkdtempSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import workflow from "../extensions/workflow-commands.ts";
import lifecycle from "../extensions/orchestration-lifecycle.ts";
import router from "../extensions/model-router.ts";
import { makePacket, runPeerReview, type PeerPlan } from "../extensions/peer-review.ts";

const root = join(import.meta.dirname, "..");
const astra = "openai-codex/gpt-6.3-astra";
const opus = "claude-opus-5-6";
const neon = "gemini-4-neon-high";
const answer = { verdict: "clear", coverage: "Checked both branches", findings: [] };
const result = { status: "SUCCESS", response: JSON.stringify(answer), num_turns: 1,
  usage: { input_tokens: 45, output_tokens: 12, total_tokens: 57 } };
const problem = { verdict: "findings", coverage: "Check boundary", findings: [
  { category: "BLOCKER", location: "app.py:1", evidence: "x is 1", check: "Assert x is 2" },
] };
const init = { event: "init", init: { model: neon, permission_mode: "request-review" } };
function executable(dir: string, name: string, body: string) {
  const path = join(dir, name);
  writeFileSync(path, "#!/usr/bin/env python3\nimport os, sys, json\n" + body + "\n", { mode: 0o755 });
  return path;
}

for (const scenario of ["audit", "local", "merge"] as const) test(
  "launcher, router and lifecycle require two fresh reviews for " + scenario,
  async t => {
  const mutate = scenario !== "audit";
  const dir = realpathSync(mkdtempSync(join(tmpdir(), "trio-test-")));
  const home = join(dir, "home"), target = join(dir, "target"), state = join(dir, "state");
  mkdirSync(home);
  const old = { ...process.env };
  t.after(() => {
    for (const k in process.env) if (!(k in old)) delete process.env[k];
    Object.assign(process.env, old);
    rmSync(dir, { recursive: true, force: true });
  });
  const env = process.env;
  Object.assign(env, { HOME: home, PI_CODING_AGENT_DIR: join(home, "agent"), PATH: dir + ":" + old.PATH,
    PI_ORCHESTRATOR_STATE_DIR: state, ANTHROPIC_API_KEY: "not-forwarded", GEMINI_API_KEY: "not-forwarded",
    GH_TOKEN: "not-forwarded" });
  delete env.PI_TARGET_REPOSITORY;
  delete env.PI_ORCHESTRATOR_MODEL_CONFIG;
  execFileSync("git", ["init", "-q", target]);
  if (scenario === "merge") {
    mkdirSync(join(target, ".pi"));
    writeFileSync(join(target, ".pi/autonomy.yaml"), readFileSync(join(root, ".pi/autonomy.yaml")));
    execFileSync("git", ["-C", target, "add", ".pi/autonomy.yaml"]);
  }
  execFileSync("git", ["-C", target, "-c", "user.name=Pico", "-c", "user.email=pico@example.org",
    "commit", "-q", "--allow-empty", "-m", "fixture"]);
  execFileSync("git", ["-C", target, "remote", "add", "origin", "git@github.com:Examplecorp/examplelab.git"]);
  const runner = join(root, "scripts/run-local.sh");
  const privateRoot = join(home, "temporary root");
  mkdirSync(privateRoot);
  env.CLAUDE_CODE_TMPDIR = privateRoot;
  const launcher = [runner, target];
  if (scenario === "local") {
    execFileSync("bash", [runner, "configure", target, "--preset", "hunt", "--delivery", "local", "--trio",
      "--thinking", "medium", "--opus-focus", "Check invented constraints", "--neon-focus", "Check source dates"]);
  } else launcher.push("--trio");
  executable(dir, "pi", "print(json.dumps([sys.argv[1:], os.environ['PI_ORCHESTRATOR_CLAUDE_BACKEND_IDENTITY'], os.environ['PI_ORCHESTRATOR_AGY_IDENTITY'], os.environ['PICO_PROFILE']]))");
  const check = [
    "assert not any(k in os.environ for k in ('GH_TOKEN','GEMINI_API_KEY','ANTHROPIC_API_KEY'))",
    "assert not os.path.exists('.git') and os.path.basename(os.getcwd()).startswith('pico-review-')",
    "assert 'diff evidence' not in str(sys.argv)",
    "assert '--disable-slash-commands' in sys.argv and '--dangerously-skip-permissions' not in sys.argv",
    "body = sys.stdin.read()",
    "assert 'diff evidence' in body and 'one branch' in body and 'both branches' not in body",
  ].join("\n");
  executable(dir, "claude", [
    "tmp = os.environ['CLAUDE_CODE_TMPDIR']",
    "assert os.path.dirname(tmp) == " + JSON.stringify(privateRoot),
    "assert os.stat(tmp).st_mode & 0o777 == 0o700 and os.stat(tmp).st_uid == os.getuid()",
    "os.mkdir(os.path.join(tmp, 'claude-' + str(os.getuid())))",
    "if sys.argv[1] == '--version': print('2.1.354 (Claude Code)'); sys.exit(0)",
    "if sys.argv[1] == 'auth': print(json.dumps(dict(loggedIn=True, authMethod='claude.ai'))); sys.exit(0)",
    check, "assert sys.argv[sys.argv.index('--model')+1]=='claude-opus-5-6'",
    "assert sys.argv[sys.argv.index('--tools')+1]=='' and '--strict-mcp-config' in sys.argv",
    "assert 'counterexamples' in body",
    ...(scenario === "local" ? ["assert 'Check invented constraints' in body and 'Check source dates' not in body"] : []),
    "print(json.dumps(dict(type='result', is_error=False, subtype='success', num_turns=1, modelUsage={'claude-opus-5-6':{}}, usage={'input_tokens':22}, result=" + JSON.stringify(JSON.stringify(answer)) + ")))",
  ].join("\n"));
  executable(dir, "agy", [
    "assert 'CLAUDE_CODE_TMPDIR' not in os.environ",
    "if sys.argv[1]=='models': print('gemini-4-neon-high  Gemini Neon (High)'); sys.exit(0)",
    check, "assert sys.argv[sys.argv.index('--mode')+1]=='plan' and sys.argv[sys.argv.index('--model')+1]=='gemini-4-neon-high'",
    "assert '--sandbox' in sys.argv and 'verdict' in json.loads(sys.argv[sys.argv.index('--json-schema')+1])['required']",
    "assert 'interfaces' in json.loads(body)['message']['content']",
    ...(scenario === "local" ? ["assert 'Check source dates' in body and 'Check invented constraints' not in body"] : []),
    "print(" + JSON.stringify(JSON.stringify(init)) + ")",
    "print(" + JSON.stringify(JSON.stringify({ event: "result", result })) + " if 'repaired' in body else " +
      JSON.stringify(JSON.stringify({ event: "result", result: { ...result, response: JSON.stringify(problem) } })) + ")",
  ].join("\n"));
  assert.notEqual(spawnSync("bash", [...launcher, "--", "--model", "wrong"]).status, 0);
  const [argv, claudePin, agyPin, profile] = JSON.parse(execFileSync("bash", launcher, { encoding: "utf8" }));
  assert.equal(argv[argv.indexOf("--model") + 1], astra);
  assert.equal(profile, "trio");
  assert.equal(argv[argv.indexOf("--thinking") + 1], scenario === "local" ? "medium" : "high");
  Object.assign(env, { PI_ORCHESTRATOR_CLAUDE_BACKEND_IDENTITY: claudePin, PI_ORCHESTRATOR_AGY_IDENTITY: agyPin, PICO_PROFILE: profile });
  const hooks = new Map<string, (...args: any[]) => any>(), tools = new Map<string, any>();
  const commands = new Map<string, any>();
  const events = new Map<string, (v: unknown) => void>();
  let prompt = "";
  const pi = {
    events: {
      on(name: string, handler: (v: unknown) => void) { events.set(name, handler); },
      emit(name: string, value: unknown) { events.get(name)?.(value); },
    },
    registerCommand(name: string, spec: unknown) { commands.set(name, spec); },
    sendUserMessage(value: string) { prompt = value; },
    on(name: string, handler: (...args: any[]) => any) { hooks.set(name, handler); },
    registerTool(tool: any) { tools.set(tool.name, tool); },
    getActiveTools() { return [...tools.keys(), "spawn_subagent"]; },
  } as unknown as ExtensionAPI;
  workflow(pi);
  lifecycle(pi);
  router(pi);
  const ctx = { cwd: target, ui: { notify() {} }, model: { provider: "openai-codex", id: "gpt-6.3-astra" },
    modelRegistry: { isUsingOAuth: () => true } };
  const hook = (name: string, e: any) => hooks.get(name)!(e, ctx);
  const call = (name: string, id: string, input: any) => hook("tool_call", { toolName: name, toolCallId: id, input });
  const report = (name: string, id: string, outcome: any) => hook("tool_result", { toolName: name, toolCallId: id, ...outcome });
  const exec = (name: string, id: string, input: any) => tools.get(name).execute(id, input, undefined, undefined, ctx);
  const record = (input: any) => exec("orchestration_record", "record", input);
  const task_id = "T1";
  const args = { classified_task: { id: task_id, goal: "Explain one branch", task_type: "review", ambiguity: 2,
    failure_cost: "low", semantic_correctness: "normal", implementation_scope: "small", implementation_required: false,
    dependencies: [], acceptance_criteria: ["Check the result"], files_or_areas: ["app.py"],
    cross_layer: false, behavior_preservation: "not_required", diagnosis_required: false, assumptions_must_be_explicit: false,
    many_routine_decisions: false, production_feature: false, security_sensitive: false, destructive_operation: false } };
  if (mutate) Object.assign(args.classified_task, {
    goal: "Add one branch", task_type: "plumbing", behavior_preservation: "preferred",
    implementation_required: true, many_routine_decisions: true,
  });
  const gemini = { task_id, step_id: "gemini_reviewer" }, claude = { task_id, step_id: "claude_reviewer" };
  assert.ok((await call("GeminiReview", "x", gemini)).block);
  const command = scenario === "audit" ? "audit" : scenario === "local" ? "orchestrate" : "orchestrate-auto";
  await commands.get(command).handler(mutate ? "Investigate x and save the experiment locally" : "Inspect x", ctx);
  await hook("before_agent_start", { prompt });
  if (scenario === "local") {
    assert.match(prompt, /rival explanations/);
    // Edits apply only to the next objective, including during a repair round.
    execFileSync("bash", [runner, "configure", target, "--opus-focus", "Changed for next run"]);
  }
  const status = await record({ action: "status" });
  const started = status.details;
  assert.equal(started.result.delivery?.mode, mutate ? scenario : undefined);
  if (mutate) assert.match(status.content[0].text, /authorizes local worktrees and commits/);
  else assert.doesNotMatch(status.content[0].text, /authorizes local worktrees and commits/);
  if (scenario === "local") {
    assert.match(status.content[0].text, /No GitHub writes/);
    assert.match(prompt, /Missing\s+`\.pi\/autonomy.yaml` means local mode/);
  }
  assert.equal(started.ok, true, JSON.stringify(started));
  ctx.modelRegistry.isUsingOAuth = () => false;
  assert.equal((await exec("route_task", "bad", args)).details.blocker_code, "MODEL_BACKEND_MISMATCH");
  ctx.modelRegistry.isUsingOAuth = () => true;
  await call("route_task", "route", args);
  const route = await exec("route_task", "route", args);
  assert.equal(route.details.ok, true, JSON.stringify(route.details));
  const ready = await report("route_task", "route", route);
  assert.match(JSON.stringify(ready), /preflight READY/);
  assert.equal((await call("GeminiReview", "early", gemini)).block, true);
  assert.equal((await call("ClaudeWorker", "bypass", { prompt: "[pico-task T1:claude_reviewer] review" })).block, true);
  const producer = { label: "T1:codex_worker", task: "check changes", model: astra };
  const candidate = mutate ? join(dir, "worker") : target;
  const integrate = { action: "integrate_begin", wave_id: "auto", path: join(dir, "integration") };
  if (mutate) {
    assert.equal(route.details.result.selected_route, "CLAUDE");
    assert.equal((await call("spawn_subagent", "unbound", producer)).block, true);
    execFileSync("git", ["-C", target, "worktree", "add", "-q", "--detach", candidate]);
    execFileSync("git", ["-C", target, "worktree", "add", "-q", "-b", `pico/${started.run_id}/delivery`, integrate.path]);
    const bind = { action: "bind_workspace", task_id, step_id: "codex_worker", path: candidate };
    assert.equal((await record({ ...bind, step_id: "gemini_reviewer" })).details.ok, false);
    assert.equal((await record(bind)).details.ok, true);
    producer.task += " in " + candidate;
  }
  ctx.modelRegistry.isUsingOAuth = () => false;
  assert.equal((await call("spawn_subagent", "changed", producer)).block, true);
  ctx.modelRegistry.isUsingOAuth = () => true;
  assert.equal(await call("spawn_subagent", "timeout", producer), undefined);
  const timeout = await report("spawn_subagent", "timeout", { details: { subagent_id: "old", model: astra },
    content: [{ type: "text", text: "subagent_id: old\n[hard timeout - session summarized] incomplete" }] });
  assert.equal(timeout.isError, true);
  assert.equal((await exec("review_packet", "tooSoon", { task_id, evidence: "x", verification: "y" })).details.ok, false);
  assert.equal(await call("spawn_subagent", "producer", producer), undefined);
  if (mutate) {
    writeFileSync(join(candidate, "app.py"), "x = 1\n");
    execFileSync("git", ["-C", candidate, "add", "app.py"]);
    execFileSync("git", ["-C", candidate, "-c", "user.name=Pico", "-c", "user.email=pico@example.org",
      "commit", "-q", "-m", "candidate"]);
  }
  await report("spawn_subagent", "producer", { details: { subagent_id: "codex1", model: astra }, content: [{ type: "text", text: "done" }] });
  assert.match((await call("GeminiReview", "nopacket", gemini)).reason, /REVIEW_PACKET_REQUIRED/);
  const input = { task_id, evidence: "diff evidence", verification: "1 test passed" };
  assert.equal((await exec("review_packet", "packet", input)).details.ok, true);
  assert.equal((await exec("review_packet", "dup", input)).details.ok, false);
  const complete = { action: "event", event: { kind: "phase", phase: task_id, status: "completed" } };
  const decision = { action: "event", event: { kind: "interaction", type: "decision", task_id,
    step_id: "review_synthesis", summary: "Both checks covered the inputs. Local test passed." } };
  assert.equal((await record(decision)).details.ok, false);
  const reviews = [["OpusReview", claude], ["GeminiReview", gemini]] as const;
  const review = (round: number) => Promise.all(reviews.map(async ([name, params]) => {
    const id = name + round;
    assert.equal(await call(name, id, params), undefined);
    const out = await exec(name, id, params);
    assert.equal(out.isError, false, JSON.stringify(out));
    const received = await report(name, id, out);
    if (out.details.verdict === "findings")
      assert.match(JSON.stringify(received), mutate ? /spawn_subagent again/ : /separate implementation task/);
    return out;
  }));
  const assessment = { revision: 0, assumption: "x already equals 2", test: "Inspect assignment",
    required: ["parser"], covered: [], direct: ["parser"], candidates: [] };
  assert.equal((await record({action:"assess", assessment})).details.result.next, "check_direct");
  const outcomes = await review(1);
  assert.match((await record({action:"status"})).content[0].text, /"review_pending":true/);
  const updated = await record({action:"assess", assessment:{ ...assessment, revision:1,
    assumption:"Assignment is incorrect", test:"Check expected value against the specification",
    evidence:{ref:"app.py:1", observation:"x is 1", outcome:"contradicts"} }});
  assert.equal(updated.details.result.change, "replace_assumption");
  assert.match((await record({action:"status"})).content[0].text, /"review_pending":false/);
  assert.equal(outcomes[0].details.packet_digest, outcomes[1].details.packet_digest);
  assert.equal((await call("GeminiReview", "duplicate", gemini)).block, true);
  assert.equal((await record(complete)).details.ok, false);
  if (mutate) {
    assert.match((await record(integrate)).content[0].text, /PARENT_REVIEW_MISSING/);
    const rejected = await record({ ...decision, event: { ...decision.event, summary: "Acknowledged. Still unresolved." } });
    assert.match(rejected.content[0].text, /PARENT_REVIEW_BLOCKER/);
    writeFileSync(join(candidate, "extra"), "unreviewed");
    assert.match((await call("spawn_subagent", "stale", producer)).reason, /REVIEW_STALE/);
    rmSync(join(candidate, "extra"));
    const repair = { ...producer, task: "Fix x and verify in " + candidate };
    assert.equal(await call("spawn_subagent", "repair", repair), undefined);
    assert.equal((await call("spawn_subagent", "simultaneous", repair)).block, true);
    assert.equal((await record(decision)).details.ok, false);
    writeFileSync(join(candidate, "app.py"), "x = 2\n");
    execFileSync("git", ["-C", candidate, "-c", "user.name=Pico", "-c", "user.email=pico@example.org",
      "commit", "-qa", "-m", "repair"]);
    await report("spawn_subagent", "repair", { details: { subagent_id: "codex2", model: astra },
      content: [{ type: "text", text: "Regression test now passes" }] });
    assert.match((await record(integrate)).content[0].text, /PARENT_REVIEW_MISSING/);
    assert.match((await call("GeminiReview", "reuse", gemini)).reason, /REVIEW_PACKET_REQUIRED/);
    assert.equal((await exec("review_packet", "fixed", { ...input, evidence: "repaired diff evidence" })).details.ok, true);
    const second = await review(2);
    assert.notEqual(outcomes[0].details.packet_digest, second[0].details.packet_digest);
    assert.equal(second[0].details.packet_digest, second[1].details.packet_digest);
    // Both structured verdicts are clear. Integration itself records their disposition.
  } else {
    assert.equal((await call("spawn_subagent", "readonly", producer)).block, true);
    assert.equal((await record(decision)).details.ok, true);
  }
  writeFileSync(join(candidate, "drift"), "later revision");
  assert.match((await record(mutate ? integrate : complete)).content[0].text, /REVIEW_STALE/);
  rmSync(join(candidate, "drift"));
  if (mutate) {
    const begin = await record(integrate);
    assert.equal(begin.details.ok, true, JSON.stringify(begin));
    const commit = execFileSync("git", ["-C", candidate, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
    execFileSync("git", ["-C", integrate.path, "merge", "--ff-only", commit]);
    const end = await record({ action: "integrate_end", wave_id: "auto" });
    assert.equal(end.details.ok, true, JSON.stringify(end));
    assert.equal(readFileSync(join(integrate.path, "app.py"), "utf8"), "x = 2\n");
    assert.equal((await call("spawn_subagent", "post", producer)).block, true);
  }
  assert.equal((await record(complete)).details.ok, true);
  const continuation = await hook("agent_before_settle", { outcome: "completed", continue: false });
  assert.equal(continuation?.continue, mutate ? true : undefined);
  assert.equal(await hook("agent_before_settle", { outcome: "completed", continue: false }), undefined);
  if (scenario === "merge") {
    assert.match(continuation.entries[0].content, /deliver/);
    const premature = await record({ action: "finish", status: "COMPLETED" });
    assert.match(premature.content[0].text, /DELIVERY_REQUIRED/);
    const local = await record({ action: "deliver", path: integrate.path, title: "Test", summary: "Check x",
      criteria: ["x is 2"], mode: "local" });
    assert.equal(local.details.result.state, "local", JSON.stringify(local));
  } else if (scenario === "local") {
    assert.match(continuation.entries[0].content, /orchestration_record finish/);
    assert.equal(existsSync(join(target, ".pi")), false);
    assert.equal(existsSync(join(target, "app.py")), false);
    const saved = execFileSync("git", ["-C", target, "show", `pico/${started.run_id}/delivery:app.py`], { encoding: "utf8" });
    assert.equal(saved, "x = 2\n");
  }
  assert.deepEqual(readdirSync(privateRoot), []);
  const finished = await record({ action: "finish", status: "COMPLETED" });
  assert.equal(finished.details.ok, true, JSON.stringify(finished));
  const raw = readFileSync(join(state, "runs", started.run_id + ".json"), "utf8");
  const parent = JSON.parse(raw).parent_orchestration;
  if (scenario === "local") assert.equal(parent.delivery.state, "local");
  assert.equal(parent.execution_profile, "trio");
  assert.equal(parent.context.worker_usage["antigravity-cli"].total_tokens, mutate ? 114 : 57);
  assert.equal(parent.context.worker_usage["claude-code"].input_tokens, mutate ? 44 : 22);
  assert.equal(parent.repair_limit, 5);
  assert.equal(parent.phases[0].repairs_used ?? 0, mutate ? 1 : 0);
  assert.equal(parent.interactions.length, 1);
  if (mutate) assert.match(parent.interactions[0].summary, /both returned clear/);
  assert.equal(parent.phases[0].workers.length, 3);
  assert.equal(parent.phases[0].reviewed_epoch, 0);
  assert.ok(!raw.includes("diff evidence"));
});

test("bounded review packets and a failing CLI never imply approval", async t => {
  const dir = mkdtempSync(join(tmpdir(), "trio-blocked-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  assert.throws(() => makePacket({}, "é".repeat(15000), "passed", dir, "rev"));
  assert.throws(() => makePacket({}, '{"password":"verysecretpassword"}', "passed", dir, "rev"));
  assert.throws(() => makePacket({}, "Bearer aaaaaaaaaaaaaaaaaaaa", "passed", dir, "rev"));
  const packet = makePacket({}, "diff", "tests", dir, "rev");
  const plan: PeerPlan = { tool: "GeminiReview", phase: "t", taskId: "t", stepId: "gemini_reviewer",
    canonical: "google/" + neon, backendModel: neon, packet, effort: "high", executable: join(dir, "agy") };
  for (const [body, code] of [
    ["print('bad json')", "REVIEW_INVALID"],
    ["print('quota exhausted',file=sys.stderr);sys.exit(1)", "MODEL_QUOTA_EXCEEDED"],
    ["print('{}')", "MODEL_BACKEND_MISMATCH"],
    ["import time; time.sleep(20)", "WORKER_TIMEOUT"],
  ]) {
    executable(dir, "agy", body);
    const outcome = await runPeerReview(plan, new AbortController().signal, code === "WORKER_TIMEOUT" ? 50 : 5000);
    assert.equal(outcome.details.blocker_code, code);
    assert.equal(outcome.isError, true);
  }
  for (const [status, response, tool] of [["WAITING", answer, false], ["SUCCESS", {}, false],
    ["SUCCESS", { ...answer, verdict: "insufficient" }, false], ["SUCCESS", answer, true]]) {
    const events = [init, ...(tool ? [{ event: "step_update", step_update: { step_type: "tool" } }] : []),
      { event: "result", result: { ...result, status, response: JSON.stringify(response) } }];
    executable(dir, "agy", "print(" + JSON.stringify(events.map(e => JSON.stringify(e)).join("\n")) + ")");
    assert.equal((await runPeerReview(plan, new AbortController().signal)).isError, true);
  }
  const finding = { category: "TEST_GAP", location: "parser:15", evidence: "Only positive values",
    check: "Assert behavior at zero" };
  const reviewed = { verdict: "findings", coverage: "Boundary tests", findings: [finding] };
  const events = [init, { event: "result", result: { ...result, response: JSON.stringify(reviewed) } }];
  executable(dir, "agy", "print(" + JSON.stringify(events.map(e => JSON.stringify(e)).join("\n")) + ")");
  const found = await runPeerReview(plan, new AbortController().signal);
  assert.equal(found.isError, false);
  assert.deepEqual(JSON.parse(found.content[0].text), reviewed);
  const controller = new AbortController();
  controller.abort();
  assert.equal((await runPeerReview(plan, controller.signal)).details.error, "WORKER_ABORTED");
  const claude = executable(dir, "claude", "print(json.dumps(dict(type='result', subtype='success', is_error=False, num_turns=1, modelUsage={'another':{}}, result='{}')))");
  const mismatch = await runPeerReview({ ...plan, tool: "OpusReview", backendModel: opus, executable: claude },
    new AbortController().signal);
  assert.equal(mismatch.details.blocker_code, "MODEL_BACKEND_MISMATCH");
  executable(dir, "claude", "sys.exit('Temp directory /tmp/claude-1000 is owned by uid 0, expected 1000.')");
  const failed = await runPeerReview({ ...plan, tool: "OpusReview", backendModel: opus, executable: claude },
    new AbortController().signal);
  assert.equal(failed.details.blocker_code, "WORKER_TEMP_DIRECTORY");
  assert.match(failed.content[0].text, /CLAUDE_CODE_TMPDIR/);
});
