/** Exercise the real workflow, CLI preference store and advice engine without sending a model request. */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import workflow from "../extensions/workflow-commands.ts";

const cli = join(import.meta.dirname, "..", "tools", "project_preferences.py");
const clear = "Fix the CSV export bug and add a regression test";
const vague = "Improve it";
const clue = "Solve the puzzle by comparing the clues against the original map.";

function fixture(t: TestContext) {
  const dir = mkdtempSync(join(tmpdir(), "pico-guidance-"));
  const home = process.env.XDG_CONFIG_HOME;
  const config = join(dir, "config");
  process.env.XDG_CONFIG_HOME = config;
  const cwd = join(dir, "project");
  t.after(() => {
    if (home === undefined) delete process.env.XDG_CONFIG_HOME;
    else process.env.XDG_CONFIG_HOME = home;
    rmSync(dir, { recursive: true, force: true });
  });
  execFileSync("git", ["init", "-q", cwd]);
  execFileSync("git", ["-C", cwd, "remote", "add", "origin", "git@github.com:example/project.git"]);
  const preferences = (...args: string[]) => JSON.parse(execFileSync("python3",
    ["-B", cli, ".", "--json", ...args], { cwd, encoding: "utf8" }));
  const files = () => {
    const path = join(config, "pi-coding-orchestrator", "projects");
    return readdirSync(path).map(name => readFileSync(join(path, name), "utf8"));
  };
  type Handler = (arg: unknown, ctx: object) => Promise<unknown>;
  const commands = new Map<string, Handler>(), hooks = new Map<string, Handler>();
  const events: { name: string; data: Record<string, unknown> }[] = [];
  const prompts: string[] = [], notices: string[] = [], dialogs: string[] = [], replies: string[] = [];
  const editor: string[] = [];
  const ctx = { cwd, mode: "tui", hasUI: true, isIdle: () => true, hasPendingMessages: () => false,
    sessionManager: { getSessionId: () => "test-session" },
    ui: {
      input: async (title: string) => { dialogs.push(title); return replies.shift(); },
      select: async (title: string, choices: string[]) => {
        dialogs.push(title);
        const choice = replies.shift();
        return choices.find(c => choice && c.startsWith(choice));
      },
      notify: (message: string) => notices.push(message),
      setEditorText: (text: string) => editor.push(text),
    },
  };
  workflow({
    on: (name: string, handler: Handler) => hooks.set(name, handler),
    registerCommand: (key: string, spec: { handler: Handler }) => commands.set(key, spec.handler),
    events: { emit: (name: string, data: Record<string, unknown>) => events.push({ name, data }) },
    sendUserMessage: (prompt: string) => prompts.push(prompt),
  } as unknown as ExtensionAPI);
  const command = (name: string, args: string) => commands.get(name)!(args, ctx);
  const hook = (type: string, data: object) => hooks.get(type)!({ type, ...data }, ctx);
  return { ctx, editor, preferences, files, command, hook, prompts, notices, events, dialogs, replies };
}

test("a vague objective can be cancelled or clarified before the delivery digest is issued", async t => {
  const h = fixture(t);
  h.preferences("--delivery", "local");
  const before = h.files();
  await h.command("orchestrate", "--draft " + vague);
  assert.equal(h.dialogs.length, 1);
  assert.equal(h.events.length, 0);
  assert.equal(h.prompts.length, 0);

  assert.equal(h.editor.at(-1), "/orchestrate --draft " + vague);
  const reply = "Fix the $& export label for fixture-317, then check the existing tests.";
  h.replies.push(reply);
  await h.command("orchestrate", "--draft " + vague);
  assert.equal(h.dialogs.length, 2);
  assert.equal(h.prompts.length, 1);
  assert.ok(h.prompts[0].includes(vague) && h.prompts[0].includes(reply));
  const digest = createHash("sha256").update(h.prompts[0]).digest("hex");
  assert.deepEqual(h.events.filter(e => e.name === "pico:direct").map(e => e.data),
    [{ digest, mode: "local", cwd: h.ctx.cwd }]);
  assert.deepEqual(h.files(), before);
});

test("clear objectives, unattended runs and one-time choices require no dialogue", async t => {
  const h = fixture(t);
  h.preferences("--preset", "coding");
  const before = h.files();
  await h.command("orchestrate", clear);
  await h.command("orchestrate-auto", vague);
  await h.command("orchestrate", "--local --preset hunt " + clear);
  assert.equal(h.dialogs.length, 0);
  assert.equal(h.prompts.length, 3);
  assert.ok(h.prompts[0].includes(clear));
  assert.ok(h.prompts[1].includes(vague));
  assert.match(h.prompts[2], /\(hunt\)/);
  assert.ok(!h.prompts[2].includes("--preset hunt"));
  assert.equal(h.events.filter(e => e.name === "pico:direct").at(-1)?.data.mode, "local");
  assert.deepEqual(h.files(), before);
});

test("ordinary input gets a private hint without changing its text or arming orchestration", async t => {
  const h = fixture(t);
  h.preferences("--guidance", "auto");
  const before = h.files();
  for (const extra of [{ source: "extension" }, { source: "rpc" }, { streamingBehavior: "steer" },
    { text: "/lookup " + clue }, { text: "PI_ORCHESTRATION_RUN_V1 " + clue }]) {
    await h.hook("input", { source: "interactive", text: clue, ...extra });
  }
  assert.equal(h.notices.length, 0);
  const token = "ghp_" + "X".repeat(34);
  const response = await h.hook("input", { source: "interactive", text: clue + " " + token });
  assert.deepEqual(response, { action: "continue" });
  assert.match(h.notices.join(" "), /hunt/i);
  assert.ok(!h.notices.join(" ").includes(token));
  assert.equal(h.dialogs.length, 0);
  assert.equal(h.prompts.length, 0);
  assert.equal(h.events.length, 0);
  assert.deepEqual(h.files(), before);
});

test("ask lets the operator choose a different mode and off suppresses interruptions", async t => {
  const h = fixture(t);
  h.preferences("--guidance", "ask");
  h.replies.push("Research");
  await h.command("orchestrate", clear);
  assert.equal(h.dialogs.length, 1);
  assert.match(h.prompts[0], /\(research\)/);
  await h.command("orchestrate-auto", vague);
  h.preferences("--guidance", "off");
  await h.command("orchestrate", vague);
  const count = h.notices.length;
  await h.hook("input", { source: "interactive", text: clue });
  assert.equal(h.notices.length, count);
  assert.equal(h.dialogs.length, 1);
  assert.equal(h.prompts.length, 3);
});

test("/initialize suggests from local context and saves only an accepted choice", async t => {
  const h = fixture(t);
  const readme = "# A treasure hunt\nFind the missing clues. Private fixture 317.\n";
  const path = join(h.ctx.cwd, "README.md");
  writeFileSync(path, readme);
  await h.command("initialize", "");
  assert.equal(h.dialogs.length, 1);
  assert.equal(h.preferences(), null);
  h.replies.push("Hunt");
  await h.command("initialize", "");
  assert.equal(h.preferences().preset, "hunt");
  assert.ok(!h.files().join("").includes("Private fixture 317"));
  assert.equal(readFileSync(path, "utf8"), readme);
  assert.equal(h.prompts.length, 0);
  assert.equal(h.events.length, 0);
});

test("feedback is offered once after settlement without holding up delivery", async t => {
  const h = fixture(t);
  await h.command("orchestrate", "--preset hunt " + clue);
  const count = h.notices.length;
  await h.hook("before_agent_start", { prompt: h.prompts[0] });
  await h.hook("agent_settled", { aborted: false });
  assert.equal(h.notices.length, count + 1);
  assert.match(h.notices.at(-1)!, /pico|feedback/i);
  await h.hook("before_agent_start", { prompt: h.prompts[0] });
  await h.hook("agent_settled", { aborted: false });
  assert.equal(h.notices.length, count + 1);
  await h.command("orchestrate", "--preset hunt " + clue);
  const next = h.notices.length;
  await h.hook("before_agent_start", { prompt: h.prompts[1] });
  await h.hook("agent_settled", { aborted: true });
  assert.equal(h.notices.length, next);
  assert.equal(h.dialogs.length, 0);
  assert.equal(h.prompts.length, 2);
});

test("/pico feedback applies to the next matching task and preserves team and delivery", async t => {
  const h = fixture(t);
  const old = process.env.PICO_PROFILE;
  process.env.PICO_PROFILE = "trio";
  t.after(() => {
    if (old === undefined) delete process.env.PICO_PROFILE;
    else process.env.PICO_PROFILE = old;
  });
  const first = h.preferences("--trio", "--delivery", "draft", "--preset", "coding");
  await h.command("orchestrate", clue);
  assert.match(h.prompts[0], /\(hunt\)/);
  await h.hook("before_agent_start", { prompt: h.prompts[0] });
  await h.hook("agent_settled", { aborted: false });
  h.replies.push("Give feedback", "Research", "Prefer Research");
  await h.command("pico", "");
  assert.equal(h.prompts.length, 1);
  assert.deepEqual(h.preferences(), { ...first, feedback: { hunt: "research" } });
  assert.ok(!h.files().join("").includes(clue));
  await h.command("orchestrate", "Find another clue on the map.");
  assert.match(h.prompts[1], /\(research\)/);
  assert.deepEqual(h.events.filter(e => e.name === "pico:direct").map(e => e.data.mode), ["draft", "draft"]);
  const focuses = h.events.filter(e => e.name === "pico:review-focus");
  assert.notEqual(focuses[0].data.OpusReview, focuses[1].data.OpusReview);
  assert.notEqual(focuses[0].data.GeminiReview, focuses[1].data.GeminiReview);
});

test("an objective entered from an empty command can narrow delivery but cannot widen it", async t => {
  const h = fixture(t);
  h.replies.push("--local " + clear, "--draft " + clear);
  await h.command("orchestrate", "");
  await h.command("orchestrate", "--local");
  assert.deepEqual(h.events.filter(e => e.name === "pico:direct").map(e => e.data.mode), ["local", "local"]);
});

test("competing outcomes get a choice and clarification can only limit delivery", async t => {
  const h = fixture(t);
  h.replies.push("Audit", "--local " + clear, "--draft " + clear);
  await h.command("orchestrate", "Audit the loader or fix it?");
  assert.match(h.prompts[0], /Prioritize Audit/);
  assert.ok(!h.events.some(e => e.name === "pico:direct"));
  assert.match(h.prompts[0], /\(audit\)/);
  await h.command("orchestrate", vague);
  await h.command("orchestrate", "--local " + vague);
  assert.deepEqual(h.events.filter(e => e.name === "pico:direct").map(e => e.data.mode), ["local", "local"]);
});

test("failed launches cannot attach feedback to an unrelated chat", async t => {
  const h = fixture(t);
  await h.command("orchestrate", clear);
  const count = h.notices.length;
  await h.hook("before_agent_start", { prompt: "Unrelated chat" });
  await h.hook("agent_settled", { aborted: false });
  assert.equal(h.notices.length, count);
  h.replies.push("Give feedback");
  await h.command("pico", "");
  assert.match(h.notices.at(-1)!, /No recent/);
});

test("chat clarification suggests the updated mode without launching a workflow", async t => {
  const h = fixture(t);
  h.replies.push("Review only");
  const result = await h.hook("input", { source: "interactive", text: "Fix it" });
  assert.deepEqual(result, { action: "transform", text: "Fix it\n\nClarification · Review only" });
  assert.equal(h.notices.length, 1);
  assert.match(h.notices[0], /Audit/);
  assert.equal(h.prompts.length, 0);
  assert.equal(h.events.length, 0);
});

test("cancelling after entering an objective restores the whole draft", async t => {
  const h = fixture(t);
  h.replies.push(vague);
  await h.command("orchestrate", "--local");
  assert.equal(h.editor.at(-1), "/orchestrate --local " + vague);
  assert.equal(h.events.length, 0);
  assert.equal(h.prompts.length, 0);
});

test("short follow-ups reuse a settled mode and respect the previous delivery limit in the same session", async t => {
  const h = fixture(t);
  h.preferences("--preset", "coding");
  const settle = async () => {
    await h.hook("before_agent_start", { prompt: h.prompts.at(-1) });
    await h.hook("agent_settled", { aborted: false });
  };
  await h.command("orchestrate", "--local " + clue);
  await settle();
  await h.command("orchestrate", "Keep going");
  await settle();
  assert.match(h.prompts[1], /\(hunt\)/);
  assert.match(h.prompts[1], /Continue only the last concrete objective/);
  assert.equal(h.notices.filter(n => n.includes("Give feedback")).length, 1);
  h.ctx.sessionManager.getSessionId = () => "another-session";
  await h.command("orchestrate", "Continue");
  assert.doesNotMatch(h.prompts[2], /Continue only the last concrete objective/);
  assert.match(h.prompts[2], /\(coding\)/);
  assert.deepEqual(h.events.filter(e => e.name === "pico:direct").map(e => e.data.mode), ["local", "local", "merge"]);
  assert.equal(h.dialogs.length, 0);
});

test("repeated chat hints and an already matching project default need no extra interaction", async t => {
  const h = fixture(t);
  writeFileSync(join(h.ctx.cwd, "README.md"), "# Treasure hunt");
  h.preferences("--preset", "hunt");
  await h.command("initialize", "");
  assert.equal(h.dialogs.length, 0);
  for (const text of [clue, "Review this other clue", clear]) {
    await h.hook("input", { source: "interactive", text });
  }
  assert.equal(h.notices.filter(n => n.includes("Suggested Hunt")).length, 1);
  assert.equal(h.notices.filter(n => n.includes("Suggested Coding")).length, 1);
});

test("delivery restrictions survive paraphrases and explicit review receives no publication grant", async t => {
  const h = fixture(t);
  for (const prompt of ["--local " + clear, "Keep going, please", "Continue the same work", "Review only. Do not edit or publish."])
    await h.command("orchestrate", prompt);
  assert.deepEqual(h.events.filter(e => e.name === "pico:direct").map(e => e.data.mode), ["local", "local", "local"]);
});

test("starter binds distinct review priorities to read-only work without granting delivery", async t => {
  const old = process.env.PICO_PROFILE;
  process.env.PICO_PROFILE = "trio";
  t.after(() => {
    if (old === undefined) delete process.env.PICO_PROFILE;
    else process.env.PICO_PROFILE = old;
  });
  const h = fixture(t);
  await h.command("orchestrate", "Read only. Draft an abstract about clinical trials");
  assert.match(h.prompts[0], /Methods reviewer/);
  assert.match(h.prompts[0], /Editor/);
  assert.equal(h.events.some(e => e.name === "pico:direct"), false);
  const focus = h.events.find(e => e.name === "pico:review-focus")!.data;
  assert.equal(focus.digest, createHash("sha256").update(h.prompts[0]).digest("hex"));
  assert.match(String(focus.GeminiReview), /denominators/);
  for (const guidance of ["off", "suggest"]) {
    h.preferences("--guidance", guidance);
    await h.command("orchestrate", "Draft an abstract about clinical trials");
    assert.doesNotMatch(h.prompts.at(-1)!, /Methods reviewer/);
  }
});
