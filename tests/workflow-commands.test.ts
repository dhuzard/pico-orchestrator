import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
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
