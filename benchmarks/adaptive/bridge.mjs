// Exercise the shipped state machine, including its input schema. No model or tool dispatch.
import { readFileSync } from "node:fs";
import { Value } from "typebox/value";
import { Assessment, Reassessment } from "../../extensions/reassessment.ts";

const assessments = JSON.parse(readFileSync(0, "utf8"));
const loop = new Reassessment();
const results = [];
for (const input of assessments) {
  if (!Value.Check(Assessment, input)) throw Error("Invalid benchmark assessment");
  const decision = loop.assess(input);
  if (!decision.ok) throw Error(decision.error);
  results.push(decision);
}
process.stdout.write(JSON.stringify(results));
