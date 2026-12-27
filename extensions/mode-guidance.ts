/** Interactive working style advice. This module cannot start runs or grant authority. */
import { createHash } from "node:crypto";
import type { ExtensionAPI, ExtensionCommandContext, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { preferenceQuery, projectPreferences, type Preferences, type Preset, type Style } from "./project-preferences.ts";

const labels = {
  hunt: "Hunt · test clues and rival explanations", research: "Research · assess evidence and uncertainty",
  coding: "Coding · implement and test", audit: "Audit · prioritize reproducible findings",
};
const presets = Object.keys(labels) as Preset[];
export const isPreset = (name: string): name is Preset => Object.hasOwn(labels, name);
const title = (name: Preset) => labels[name].split(" ")[0];

type Advice = {
  preset: Preset | null; detected?: Preset; reason: string; question: string | null;
  source: "command" | "prompt" | "project" | "saved" | "session" | "none"; alternatives?: Preset[];
};
type Context = { preferences: Preferences | null; advice: Advice; styles: Record<Preset, Style> };
type Choice = { session: string; cwd: string; used: Preset; detected?: Preset; delivery?: string };
type GuidedTask = { auditOnly?: boolean; preferences: Preferences | null; style: Style | null; clarification?: string; choice?: Choice; continuation?: Choice };

function inspect(cwd: string, command: string, objective: string) {
  return preferenceQuery<Context>(cwd, ["--advise", command], objective);
}

function interactive(ctx: ExtensionContext) {
  return ctx.mode === "tui" && ctx.hasUI && ctx.isIdle();
}

function describe(advice: Advice) {
  return advice.preset ? `Suggested ${title(advice.preset)} · ${advice.reason}` : advice.reason;
}

async function choose(ctx: ExtensionContext, prompt: string, first: Preset | null) {
  const options = first ? [first, ...presets.filter(k => k !== first)] : presets;
  const picked = await ctx.ui.select(prompt, options.map(k => labels[k]));
  return presets.find(k => labels[k] === picked);
}

async function clarify(ctx: ExtensionContext, advice: Advice) {
  if (!advice.question) return;
  if (advice.alternatives) {
    const outcomes = advice.alternatives.map(name => labels[name]);
    const answer = await ctx.ui.select(advice.question, [...outcomes, "Describe a different result"]);
    if (!answer) return;
    const preset = advice.alternatives[outcomes.indexOf(answer)];
    if (preset) return { preset, text: `Prioritize ${title(preset)} for this request.` };
  }
  const text = (await ctx.ui.input(advice.question, "Describe the expected result or press Esc to edit"))?.trim();
  return text ? { text } : undefined;
}

export async function initializeMode(ctx: ExtensionCommandContext, objective: string) {
  if (!interactive(ctx)) return;
  const { advice, preferences: p } = await inspect(ctx.cwd, "initialize", objective);
  if (p?.guidance === "off") return;
  if (p?.guidance === "suggest") { ctx.ui.notify(describe(advice), "info"); return; }
  if (p?.preset_selected && p.guidance === "auto" && (!advice.preset || advice.preset === p.preset)) {
    ctx.ui.notify(`Keeping ${title(p.preset)}. ${advice.reason} Change it with /pico.`, "info");
    return;
  }
  const saved = p?.preset_selected ? ` Current default · ${title(p.preset)}.` : "";
  const name = await choose(ctx, `${describe(advice)}${saved}\nWhich default should I save? Esc leaves settings unchanged.`,
    advice.preset ?? p?.preset ?? null);
  if (name) {
    await projectPreferences(ctx.cwd, "--preset", name);
    ctx.ui.notify(`Saved ${title(name)} for this project.`, "info");
  }
}

async function guideTask(ctx: ExtensionCommandContext, command: string, objective: string,
                         override?: Preset, previous?: Choice): Promise<GuidedTask | null> {
  const ui = interactive(ctx);
  if (!ui && !override) {
    const preferences = await projectPreferences(ctx.cwd);
    return { preferences, style: preferences };
  }
  let { advice, preferences, styles } = await inspect(ctx.cwd, command, objective);
  const guidance = ui ? preferences?.guidance ?? "auto" : "off";
  if (guidance === "off") return { preferences, style: override ? styles[override] : preferences };
  const continuation = previous?.delivery && (command === "orchestrate" || command === "orchestrate-auto") &&
    /^(?:continue|keep going|go on|carry on|continue comme ça|poursuis|reprends|on continue)[.! ]*$/i.test(objective)
    ? previous : undefined;
  if (continuation) {
    advice = { preset: continuation.used, source: "session", question: null,
      reason: "Continuing the last workflow in this session." };
  }
  const ask = command !== "orchestrate-auto" && !override && guidance !== "suggest";
  let clarification: string | undefined;
  let chosen: Preset | undefined;
  if (ask && advice.question) {
    const reply = await clarify(ctx, advice);
    if (!reply) return null;
    clarification = reply.text;
    chosen = reply.preset;
    if (!chosen) {
      const original = advice;
      ({ advice, preferences, styles } = await inspect(ctx.cwd, command, clarification));
      if (advice.source !== "prompt" && original.preset && original.source === "prompt") advice = original;
    }
  }
  let name = override ?? chosen ?? advice.preset;
  if (ask && guidance === "ask" && !chosen) {
    const selected = await choose(ctx, `${describe(advice)}\nWhich mode should I use for this request?`, name);
    if (!selected) return null;
    name = selected;
  } else if (guidance === "suggest" && !override) {
    ctx.ui.notify(describe(advice), "info");
    return { preferences, style: preferences, continuation };
  } else if (name) {
    ctx.ui.notify(override || chosen ? `Using ${title(name)} for this request.` : `${title(name)} · ${advice.reason}`, "info");
  }
  const style = name ? styles[name] : preferences;
  const choice = name ? { session: ctx.sessionManager.getSessionId(), cwd: ctx.cwd, used: name,
    detected: advice.source === "prompt" ? advice.detected ?? advice.preset ?? undefined : undefined } : undefined;
  return { preferences, style, clarification, choice, continuation, auditOnly: chosen === "audit" };
}

export function registerGuidance(pi: ExtensionAPI) {
  let pending: { choice: Choice; digest: string } | undefined;
  let active: Choice | undefined, last: Choice | undefined;
  const matches = (entry: Choice | undefined, ctx: ExtensionContext): entry is Choice =>
    !!entry && entry.cwd === ctx.cwd && entry.session === ctx.sessionManager.getSessionId();

  let hinted: Choice | undefined, invited: Choice | undefined;
  pi.on("input", async (event, ctx) => {
    const text = event.text.trim();
    if (event.source !== "interactive" || event.streamingBehavior || !text || text.startsWith("/") ||
        text.includes("PI_ORCHESTRATION_RUN_V1") || !interactive(ctx)) return { action: "continue" };
    // A normal chat prompt is never promoted into an orchestration command.
    try {
      const { advice, preferences } = await inspect(ctx.cwd, "input", text);
      if (advice.source === "prompt" && advice.preset && !advice.question &&
          (!matches(hinted, ctx) || hinted.used !== advice.preset)) {
        ctx.ui.notify(`${describe(advice)} Use /orchestrate for a workflow.`, "info");
        hinted = { session: ctx.sessionManager.getSessionId(), cwd: ctx.cwd, used: advice.preset };
      }
      if (advice.question && !event.images?.length && preferences?.guidance !== "suggest") {
        const reply = await clarify(ctx, advice);
        if (!reply || reply.text.includes("PI_ORCHESTRATION_RUN_V1")) {
          ctx.ui.setEditorText(event.text);
          return { action: "handled" };
        }
        const mode = reply.preset ?? (await inspect(ctx.cwd, "input", reply.text)).advice.preset;
        if (mode) ctx.ui.notify(`Suggested ${title(mode)} after clarification. Use /orchestrate for a workflow.`, "info");
        return { action: "transform", text: event.text + "\n\nClarification · " + reply.text };
      }
    } catch {
      ctx.ui.notify("Mode advice unavailable. Check your project settings with /pico.", "warning");
    }
    return { action: "continue" };
  });
  // sendUserMessage can fail before Pi starts the workflow. Match the actual
  // prompt so a later chat cannot receive feedback for a failed launch.
  pi.on("before_agent_start", (event, ctx) => {
    if (!("prompt" in event)) return;
    const candidate = pending;
    pending = undefined;
    if (candidate && matches(candidate.choice, ctx) &&
        candidate.digest === createHash("sha256").update(event.prompt).digest("hex")) active = candidate.choice;
  });
  pi.on("agent_settled", (event, ctx) => {
    const task = active;
    active = undefined;
    if (event.aborted || !matches(task, ctx) || !ctx.hasUI) return;
    last = task;
    if (matches(invited, ctx) && invited.used === task.used) return;
    invited = task;
    ctx.ui.notify(`Did ${title(task.used)} fit? Open /pico and choose Give feedback.`, "info");
  });

  async function feedback(ctx: ExtensionCommandContext) {
    const task = last;
    if (!matches(task, ctx)) { ctx.ui.notify("No recent guided workflow in this session.", "info"); return; }
    const selected = await choose(ctx, `Which mode best fits that request? I used ${title(task.used)}.`, task.used);
    if (!selected) return;
    const byIntent = task.detected && `Prefer ${title(selected)} for prompts classified as ${title(task.detected)}`;
    const project = `Save ${title(selected)} when the prompt gives no clear signal`;
    const scope = await ctx.ui.select("What should I remember?", [...(byIntent ? [byIntent] : []), project, "Nothing"]);
    if (scope === project) await projectPreferences(ctx.cwd, "--preset", selected);
    else if (task.detected && scope === byIntent) await projectPreferences(ctx.cwd, "--prefer", task.detected, selected);
    else return;
    ctx.ui.notify("Saved this preference for future requests in this checkout.", "info");
  }
  return {
    feedback,
    guide(ctx: ExtensionCommandContext, command: string, objective: string, override?: Preset) {
      return guideTask(ctx, command, objective, override, matches(last, ctx) ? last : undefined);
    },
    launching(digest: string, choice?: Choice, delivery?: string) {
      last = undefined;
      pending = choice ? { choice: { ...choice, delivery }, digest } : undefined;
    },
  };
}
