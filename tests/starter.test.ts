import { test } from "node:test";
import assert from "node:assert/strict";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { starter, reviewerFocus, renderStarter } from "../extensions/starter.ts";

const missing = {} as ExtensionAPI;

test("combine scientific writing and creative problem solving, including French", () => {
  const plan = starter(missing, "Rédige un article sur les biais de cette étude clinique");
  assert.deepEqual(plan.modes, ["writing", "research"]);
  assert.deepEqual(starter(missing, "Brainstorm unconventional hypotheses to solve this").modes, ["creative", "problem"]);
  assert.deepEqual(starter(missing, "Write a function to parse CSV").modes, ["coding"]);
  assert.deepEqual(starter(missing, "Write an email about the API", "coding").modes, ["writing"]);
  assert.deepEqual(starter(missing, "Inspect code", "coding", true).modes, ["audit"]);
  assert.equal(plan.tools, null);
  assert.match(plan.strategy, /Independent check/);
  assert.match(starter(missing, "Brainstorm hypotheses").strategy, /Explore then test/);
  assert.match(starter(missing, "Draft an email").strategy, /Focused task/);
  assert.deepEqual(starter(missing, "Check the original map", "hunt").modes, ["problem"]);
  const review = reviewerFocus(plan, "Keep this priority.");
  assert.match(review.OpusReview, /^Keep this priority.*confounding/);
  assert.match(review.GeminiReview, /citations.*denominators/);
  assert.equal(reviewerFocus(plan, "X".repeat(399)).OpusReview.length, 399);
});

test("only active matches and skill commands, names only, bounded and stable", () => {
  const names = ["mcp__pubmed__search", "mcp__pubmed__delete", "mcp__papers__find", "mcp__literature", "papers\nmalicious", "mcp__citation", "calendar"];
  const host = {
    getActiveTools: () => names,
    getAllTools: () => [...names, "inactive_pubmed"].map(name => ({name, description: "PRIVATE"})),
    getCommands: () => [{source:"skill", name:"skill:statistics"}, {source:"prompt", name:"pubmed"}],
  } as unknown as ExtensionAPI;
  const plan = starter(host, "Review clinical studies using PubMed");
  assert.equal(plan.tools?.length, 3);
  assert.equal(plan.tools?.[0], names[0]);
  assert.deepEqual(plan.skills, ["skill:statistics"]);
  assert.doesNotMatch(renderStarter(plan), /PRIVATE|delete|inactive|malicious|calendar/);
  names.reverse();
  assert.deepEqual(starter(host, "Review clinical studies using PubMed"), plan);
  names.length = 0;
  assert.deepEqual(starter(host, "Review clinical studies").tools, []);
});
