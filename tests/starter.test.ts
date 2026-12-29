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

test("identify the deliverable separately from the subject in English and French", () => {
  for (const prompt of [
    "Fix an outdated URL in the API handbook", "Write a note about how to migrate records",
    "Corrige le lien dans le guide de migration", "Draft release notes about the parser patch",
    "Document the database migration", "Summarize the fix without changing code",
  ]) assert.deepEqual(starter(missing, prompt, "coding").modes, ["writing"], prompt);
  for (const prompt of [
    "Rewrite customer rows into a new schema", "Edit the workflow YAML", "Migrate the database",
    "Écris une fonction de conversion", "Add a new field to the account model",
    "Bump the runtime version in CI", "Generate Python adapters for the interface",
  ]) assert.deepEqual(starter(missing, prompt).modes, ["coding"], prompt);
  for (const prompt of [
    "Fix the parser and update the README", "Write a Python script, then draft a guide",
    "Document the API and implement the endpoint", "Corrige le module puis rédige une note",
  ]) assert.deepEqual(starter(missing, prompt).modes, ["writing","coding"], prompt);
  assert.deepEqual(starter(missing, "Review the parser. Do not fix it.", "audit").modes, ["audit"]);
  assert.deepEqual(starter(missing, "Explain why the code fails without editing it").modes, ["problem"]);
  assert.deepEqual(starter(missing, "Write a guide to clinical study design").modes, ["writing","research"]);
  assert.deepEqual(starter(missing, "Produce a read-only test plan. Do not implement changes.", "coding", true).modes,
    ["writing","problem"]);
  assert.deepEqual(starter(missing, "Edit the API docs and fix the login bug").modes, ["writing","coding"]);
  assert.ok(!starter(missing, "Do not fix the code", "coding").modes.includes("coding"));
  assert.ok(!starter(missing, "Fix the parser and write a guide", "coding", true).modes.includes("coding"));
});

test("source exclusions supersede active inventory matches", () => {
  const host = {getActiveTools:()=>["mcp__pubmed__search"],getAllTools:()=>[{name:"mcp__pubmed__search"}],
    getCommands:()=>[{name:"skill:pubmed",source:"skill"}]} as unknown as ExtensionAPI;
  for (const q of ["Use only supplied papers. No external calls.","Stay offline.","Travaille hors ligne."]) {
    const plan = starter(host,"PubMed RCT "+q);
    assert.deepEqual(plan.tools,[]);
    assert.deepEqual(plan.skills,[]);
    assert.ok(plan.modes.includes("research"));
  }
});
