import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { execFileSync } from "node:child_process";
import { join } from "node:path";
import test from "node:test";
import { createHash } from "node:crypto";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import workflow, { WORKFLOW_COMMANDS } from "../extensions/workflow-commands.ts";

const ROOT = join(import.meta.dirname, "..");
const MISSION_COMMANDS = ["deliver","deliver-status","deliver-brief","deliver-link","deliver-pause","deliver-resume","deliver-cancel"];

test("documented workflow commands match exported registry", () => {
  const readme = readFileSync(join(ROOT, "README.md"), "utf8");
  const marker = "<!-- workflow-command-registry -->";
  const line = readme.split("\n").find((value) => value.startsWith(marker));
  assert.ok(line, "README must contain the machine-checked workflow command registry");
  const documented = line.slice(marker.length).trim().split(/\s+/).filter(Boolean).map(x=>x.replace(/^\//,""));
  assert.deepEqual(documented, [...WORKFLOW_COMMANDS]);
});

test("launcher loads every command-providing extension", () => {
  const helper = readFileSync(join(ROOT, "scripts", "use-latest.sh"), "utf8");
  assert.match(helper, /extensions\/workflow-commands\.ts/);
  assert.match(helper, /extensions\/mission-controller\.ts/);
  for (const command of MISSION_COMMANDS) {
    const mission = readFileSync(join(ROOT, "extensions", "mission-controller.ts"), "utf8");
    assert.ok(mission.includes(`registerCommand("${command}"`), `missing /${command}`);
  }
});

test("only direct commands bind a delivery mode to the actual user prompt and working directory", async () => {
  const commands = new Map<string, (args: string, ctx: object) => Promise<void>>();
  const events: unknown[] = [], prompts: string[] = [];
  workflow({
    on: () => {},
    registerCommand: (key: string, spec: { handler: (args: string, ctx: object) => Promise<void> }) => commands.set(key, spec.handler),
    events: { emit: (name: string, data: unknown) => events.push({ name, data }) },
    sendUserMessage: (prompt: string) => prompts.push(prompt),
  } as unknown as ExtensionAPI);
  for (const [command, args, mode] of [
    ["orchestrate", "Fix parser", "merge"], ["orchestrate", "--draft Fix parser", "draft"],
    ["orchestrate", "--local Fix parser", "local"], ["orchestrate-auto", "Fix parser", "merge"],
    ["audit", "--fix Fix parser", null], ["plan-implementation", "Fix parser", null],
  ] as const) {
    await commands.get(command)!(args, { cwd: ROOT });
    const prompt = prompts.pop()!;
    assert.match(prompt, /Fix parser/);
    const digest = createHash("sha256").update(prompt).digest("hex");
    assert.deepEqual(events.splice(0), mode ? [{ name: "pico:direct", data: { digest, cwd: ROOT, mode } }] : []);
  }
});

test("/pico persists scoped preferences and inserts a saved objective without launching it", async t => {
  const dir = mkdtempSync(join(tmpdir(), "pico-menu-"));
  const home = process.env.XDG_CONFIG_HOME;
  process.env.XDG_CONFIG_HOME = join(dir, "config");
  t.after(() => {
    if (home === undefined) delete process.env.XDG_CONFIG_HOME;
    else process.env.XDG_CONFIG_HOME = home;
    rmSync(dir, { recursive: true, force: true });
  });
  const commands = new Map<string, (args: string, ctx: object) => Promise<void>>();
  const prompts: string[] = [], notices: string[] = [], events: { name: string; data: any }[] = [];
  workflow({
    on: () => {},
    registerCommand: (key: string, spec: { handler: (args: string, ctx: object) => Promise<void> }) => commands.set(key, spec.handler),
    events: { emit: (name: string, data: unknown) => events.push({ name, data }) },
    sendUserMessage: (prompt: string) => prompts.push(prompt),
  } as unknown as ExtensionAPI);
  const target = join(dir, "app"), other = join(dir, "other repo");
  for (const [cwd, repo] of [[target, "app"], [other, "notes"]]) {
    execFileSync("git", ["init", "-q", cwd]);
    execFileSync("git", ["-C", cwd, "remote", "add", "origin", `git@github.com:example/${repo}.git`]);
    execFileSync("git", ["-C", cwd, "-c", "user.name=Pico", "-c", "user.email=pico@example.org",
      "commit", "-q", "--allow-empty", "-m", "fixture"]);
  }
  let editor = "";
  const selections = ["Change preset", "hunt", "Response language", "Delivery limit", "local",
    "Link a reference checkout", "Save prompt", "Done"];
  const values = ["French", other, "check", "Check the $& evidence"];
  const ctx = { cwd: target, hasUI: true, ui: {
    select: async (_: string, choices: string[]) => {
      const next = selections.shift();
      return choices.find(c => next && c.startsWith(next));
    },
    input: async () => values.shift(),
    setEditorText: (s: string) => { editor = s; },
    notify: (message: string, level: string) => { if (level === "error") notices.push(message); },
  } };
  await commands.get("pico")!("", ctx);
  await commands.get("pico")!("check", ctx);
  assert.equal(notices.length, 0);
  assert.equal(editor, "/orchestrate Check the $& evidence");
  assert.equal(events.length, 0);
  assert.equal(prompts.length, 0);
  await commands.get("orchestrate")!("--draft Check the $& evidence", ctx);
  assert.match(prompts[0], /rival explanations/);
  assert.match(prompts[0], /in French/);
  assert.ok(prompts[0].includes("Check the $& evidence"));
  assert.match(prompts[0], /example\/notes/);
  const event = events.find(e => e.name === "pico:direct")!;
  assert.equal(event.data.mode, "local");
  assert.equal(event.data.digest, createHash("sha256").update(prompts[0]).digest("hex"));
  await commands.get("audit")!("Inspect", ctx);
  assert.equal(events.filter(e => e.name === "pico:direct").length, 1);
  execFileSync("git", ["-C", other, "remote", "remove", "origin"]);
  await commands.get("orchestrate")!("Next run", ctx);
  assert.match(notices[0], /--unlink/);
  assert.equal(prompts.length, 2);
});
