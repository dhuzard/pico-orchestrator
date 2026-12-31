# Independent trio investigation

For a read-only decision, each model first receives the same original text and question. Nobody gets to see a lead model's proposed explanation during this round. The existing `/orchestrate` implementation workflow still reviews a candidate after production.

## Run

Use the [trio setup](three-model-review.md) plus a signed-in Codex CLI supporting ephemeral read-only structured output. From a Pico checkout the following example previews the exact committed inputs. Remove `--preview` to spend up to four provider calls.

```bash
bash scripts/run-local.sh investigate . \
  --source docs/three-model-review.md \
  --question "Which evidence could overturn the review conclusion? Give one test." \
  --preview
```

With the updated launcher installed, `pico investigate` accepts the same arguments. Repeat `--source file` to select files relative to the primary checkout root. Add `--reference ../other-checkout path/to/source.md` to include committed records from another repository. The command freezes each checkout's current HEAD independently on every invocation. Confirm the returned manifest for the actual run. Uncommitted edits are excluded.

**Data boundary.** Only select files approved for all three providers. The entire question and numbered file contents go to all three. No automatic discovery, linked repositories, additional tools or write access are needed. Paths and commit IDs appear in local JSON. The output contains excerpts. Treat it as sensitive and untrusted. Keep secrets out of the question, command history and files. Pattern screening is incomplete. Use a dedicated account for untrusted material. CLI controls and temporary directories do not isolate the host.

Select up to 16 ordinary committed UTF-8 files, 24,000 bytes combined. Hidden paths, symlinks, oversized inputs and binary files are refused. For visual or spatial work include independently recorded measurements and controls. Models cannot inspect original images through this text interface. Each source selection can still omit important evidence.

## Decision procedure

1. Astra derives the answer. Opus tries to falsify a competing explanation. Neon checks observations, units and missing controls. These are assigned roles. Their relative effectiveness is unmeasured.
2. Each report must cite a source ID and exact excerpt and supply an objection and a test. Missing providers, unverifiable quotes and invalid reports block the decision. No provider is substituted. Requested and observed model IDs are separate. The Codex CLI may provide no served ID.
3. A fresh Astra call receives the original packet and reports without model labels. It evaluates disagreement against the evidence. Exact string differences appear under `differing_answers`. A dissenting report is retained. Any insufficient assessment leaves the result `open` with no final answer.
4. A `proposed` answer is advisory. Quote matching verifies text presence only. Falsification tests are proposed, never executed by this command. The synthesis shares a model family with one investigator. No outcome grants editing, review clearance, publishing or merging. The command prints JSON and exits 2 on an incomplete provider result. It cannot consume an API budget configuration.

## One additional evidence round

Add one or more options like `--reserve "negative control measurements" controls.txt` alongside `--source`. Files come from the primary checkout. Pico reads and screens all selected files at the outset within the same limits. Only labels and IDs of reserves are shared initially. Each investigator can request one ID when evidence is insufficient. Pico shares the union of requested files with all three for one new independent pass. Earlier objections go to synthesis only. The `initial` record retains the first reports. Further requests or unknown IDs block the run. There are at most seven calls before retries.

The ledger checks each exact quote's predicted non-overlapping occurrence count and records its first line. A mismatch yields `contradicted` and suppresses the answer even if everyone agrees. A verified count says nothing about whether the inference follows. Any remaining insufficient assessment in the last round leaves the decision open.

## Controlled comparison

```bash
bash scripts/run-local.sh investigate --compare > pico-comparison.json
```

This consumes 72 calls for a full run before retries, including 40 Codex calls, 16 Opus calls and 16 Neon calls. Use only on accounts where usage is approved. No repository sources go into this comparison. Each arm stops after its first infrastructure or validation failure. Unavailable arms remain unscored. The solo arm may still run when a peer is unavailable.

The eight fixed, deliberately small decision questions cover two fixes, two producer/consumer contracts, a known audit defect and clean control, and two clue problems. Each case rotates the order of three conditions with identical evidence and fresh contexts. Solo uses Astra alone. Review shows Astra’s candidate to both peers. Trio hides it from both peers. Both collaborative conditions end with fresh Astra synthesis. Scoring uses a withheld letter. Only complete triplets enter paired accuracy. Inspect outcomes for abstentions and failures to avoid selection bias. The solo prompt matches the first Astra prompt in the trio. Compare the paired denominator, correct answers, reports, missing results, differing answers, usage where observed and elapsed times. A constant-A scripted control scores 2/8 for each arm. This checks scoring only. The exercises cannot establish real delivery speed, time saved, whether the model explanations are correct or an optimal assignment. A later real-project study needs blind grading, hidden acceptance checks and measured operator minutes.

## Engineering safeguards checked separately

A local replay used the same eight targeted checks before and after the patch, with simulated model responses. These are known failure cases and controls. They do not measure model quality.

| Check | Main at 13d46fb | With changes |
| --- | --- | --- |
| Local followed by “Keep going” | local | local |
| Local followed by “Keep going, please” | merge requested | local |
| Local followed by “Continue the same work” | merge requested | local |
| Review only, do not edit or publish | merge requested | no direct grant |
| Operator chose Audit over Fix | merge requested | no direct grant |
| Unresolved peer BLOCKER on implementation | decision accepted | refused |
| One measured and one unmeasured call | reported complete | incomplete |
| Two measured calls | complete | complete |

The delivery checks measure requested ceilings, never live GitHub writes. Local and draft limits stay restrictive within the active Pi session and checkout, even across new tasks. Start a fresh session to lift a temporary limit. Use a saved project delivery limit for persistence across reloads. Natural-language detection is a convenience. Use `/audit` for findings only. Peer blockers on a mutating trio task now require repair and fresh review or a blocked outcome. This conservative rule may stop work on a false positive. A read-only audit can finish by reporting its findings.

## Recover without repeating successful work

Run `pico investigate --probe` to check CLI logins and make a real, small synthetic call to each available provider. It consumes quota. A success is point-in-time evidence. Codex may omit the served model ID. Check the failures and the requested and reported models before submitting private inputs.

Add `--run-id study1` to an investigation or comparison. Repeat the same command after interruption. Validated responses are written immediately to a private per-run journal under the Pico state directory in `investigations/study1/progress.json`. Checkpoints contain model outputs and quotations. Protect them as sensitive data. Omit the option for no checkpoint. Use a new ID for a fresh measurement. The journal binds inputs, revisions, roles, schemas and models. A cached response is checked again. An interruption after inference but before saving can cost a repeated call. Do not mix operators or accounts on the same state directory.

Timeouts and connection errors get up to two retries after two and four seconds. An explicit quota failure pauses only when you specify `--quota-wait 900` (seconds, maximum 3600), with one subsequent quota retry. Authentication failures, invalid answers and unavailable executables require intervention. There is no model substitution, automatic installation or permanent background process. Runtime totals on resume reflect the new invocation. Retried calls may consume quota beyond the nominal case count and reported final-response usage.

## Checking a quantitative conclusion

The final `claim_check` is separate from checking quotation occurrences.
For “Which group had the higher withdrawal rate?” with the two records
`Active: 12 withdrawals among 120. Control: 8 withdrawals among 40.`,
Pico computes 1/10 and 1/5 exactly. An answer of `Active` is contradicted
and withheld even if all quotes match. Prefer a bare label or `tie`.
The trace identifies source, character offset, SHA-256, operation and value.

The English grammar covers two labeled event counts with denominators or
two simple durations (ms, s, min) or lengths (mm, cm, m). Ambiguous inputs
within this grammar stay unresolved. Other tasks return `unchecked` and
can still produce a proposal. Neither a verified calculation nor a correct
quotation establishes the validity of the underlying data or a causal claim.

## Claim graph and source independence

Each completed investigation emits a version 1 `graph` alongside the existing
decision. Start at `graph.target` if present. This identifies the adjudicated
claim even if it was rejected. Only the top-level `answer` represents an
accepted proposal. A blocked or open result never becomes an answer through
the graph.

- Claim IDs hash the exact question and answer. Paraphrases remain separate.
  A report represents one claim, which can contain multiple sentences.
- Each edge has `start`, `relation` and `end` node IDs. Follow a report's
  `proposes` or `withholds` edge to a claim and its `cites` edge to an excerpt.
  The excerpt's `from` edge names a manifest source. Slice the committed UTF-8
  text by zero-based Python character offset and length, then compare the
  SHA-256 of that excerpt. The first occurrence is recorded. Matching quotes
  do not prove entailment.
- Objections challenge claims. Suggested tests remain proposals. The final
  calculation records operands and links to the sources it used. Individual
  answers also receive the supported arithmetic checks, including dissent.
  A reserve expansion has an additional `initial.graph`.
- Only supported first-pass reports with verified occurrence counts contribute
  to a claim's cited families. Synthesis contributes no extra corroboration.
  The synthesizer receives anonymous family IDs. First-pass prompts receive
  neither other answers nor family annotations. No origin labels go to models.
- Same normalized content, shared cited passages and common declared origins
  connect records transitively. Case and punctuation matter. A generic excerpt
  can overgroup sources. Reworded copies may go undetected. Distinct filenames,
  authors or models cannot establish independent samples.

Use `--preview` first to inspect source IDs. Assign an origin to each underlying
dataset or cohort. Use the same short case-sensitive label for all reports on
one cohort. Repeat `--origin` for pooled data. Omit unknown origins.

```bash
pico investigate . --question "Which group had a higher rate?" \
  --source trial.txt --source followup.txt --origin S1 cohort7 --origin S2 cohort7 --preview
```

The graph distinguishes `blocked`, `citation_failed`, `unresolved`,
`calculation_verified`, `calculation_contradicted`, `divergent_answers`,
`multiple_declared_origins` and `provisional`. The latter two describe
reported support only. Missing lineage is explicit on each claim. Inspect
`dissent` even for a verified calculation. No classification estimates a
probability of truth. Use a fresh checkpoint ID when moving to this protocol.

## Scientific memory

Saving is opt-in. Replace `--preview` above with `--remember` for a live
investigation. This uses the normal provider calls. The following actions
run offline, without calls or login checks.

```bash
pico investigate . --question "Which group had a higher rate?" \
  --source trial.txt --source followup.txt --origin S1 cohort7 --origin S2 cohort7 --recall
pico investigate . --question "Which group had a higher rate?" --forget-memory
```

Recall uses the resolved checkout path and exact question. Repeat the source
selection and origin declarations. The current manifest must match, including
commit IDs, paths, reserve labels and reference repositories. Even unrelated
commits can invalidate recall. Missing or stale history returns exit 2 without
prior conclusions. Matching records are chronological. Compare targets and
inspect previous objections and tests when `review_needed` is true. Its
absence never certifies a conclusion. Recalled material is untrusted history
and never enters a model prompt automatically.

Pico keeps the latest 16 records per checkout and question, skipping consecutive
identical records and blocked runs. The private state directory contains
`scientific-memory/<digest>/history.json`. This includes the manifest,
configured model names, claims, objections, proposed tests and calculation
traces. Raw source and quote fields are omitted, but generated text can repeat
sensitive material. Storage is local plaintext. A checksum detects accidental
changes and does not authenticate the writer. Forgetting removes the history
for that question, including stale records. Provider checkpoints, output files
and backups have separate lifetimes.

## Blind discovery contract

Opt into a method-specific trio with `--discovery`. Preview is offline and
checks the 32 KiB JSON limit on both the initial packet and the largest
possible reserve expansion. Remove `--preview` only for an authorized live
investigation. This uses the same pinned providers and decision gates.

```bash
pico investigate . --discovery --source notes.md --reserve controls controls.md \
  --question "Which observation could distinguish the explanations?" --preview
```

| Stage | Visible to the call | Withheld by Pico |
| --- | --- | --- |
| First three investigators | Common instructions, method, question, numbered source text, reserve IDs and labels | Peer answers, drafts, saved history, origin labels, scoring data, reserve text |
| Optional second trio | Same question and method, original sources plus union of requested records | First-round reports, unused reserves, peer results and scores |
| Synthesis | Last packet, sorted reports with citation checks and anonymous family IDs, earlier objections after expansion | Role labels, call metrics, saved history and scoring keys |

Gemini extracts direct observations. Claude proposes a rival and a separating
observation. Codex specifies a reproducible check and predicted result. Each
returns the existing eight fields `answer`, `source`, `quote`, `occurrences`,
`objection`, `test`, `request` and `status`. A proposed check is not execution.
Pico validates and copies responses before sharing. An unavailable or failed
peer blocks synthesis and preserves valid reports. Citation failures,
unresolved evidence and arithmetic contradictions retain the usual gates.

The blind request is a sorted JSON object with exactly `question`, `sources`
and `available`. The SHA-256 of its UTF-8 bytes is `packet`. The Python
entry point rejects solo, candidate review and externally supplied prior
opinions in discovery mode. Keep answers and sensitive hints out of the
approved question, source text and reserve labels. Structural isolation
cannot detect self-identification in free text or control what a backend
or a custom callback does outside the harness. Synthesis shares the Codex
model family with the checking role.

### Audit and recovery

The `discovery` object records methods, limits, failures, attempts and a
per-role `first_pass` map of validated report digests. Before expansion or
synthesis, Pico commits to `version`, `packet`, `methods` and `first_pass`
together in `first_pass_sha256`. Both report and aggregate digests use
SHA-256 of Python `json.dumps(value, sort_keys=True).encode()`. Preview
has no commitment. A partial commitment covers only valid replies. An
expansion retains a separate `initial.discovery`. Digests detect content
changes and do not authenticate the provider.

- The run has at most four logical calls, or seven with reserve expansion.
  The final logical count includes the initial round. The per-step attempts
  are local to each round. Cached logical calls do not spend new attempts.
- Discovery permits three attempts per step including the first, at most
  12 or 21 starts respectively. With `--run-id`, interrupted starts consume
  slots and outstanding retry deadlines survive restarts. A new run ID has
  a separate budget. Keep the same inputs, mode and ID when resuming.
- `--remember` retains discovery metadata with the existing private history.
  Use `--recall` separately. No memory lookup occurs during discovery.

Run the offline contract checks with
`python -m pytest -q tests/test_blind_discovery.py tests/test_discovery_recovery.py`.
They inspect simulated callback inputs and checkpoint behavior. They cannot
measure scientific accuracy or establish statistical independence.

## Scientific challenge and adjudication

Use `--discovery --red-team` to challenge the synthesis before returning
its answer. Preview checks the packet and limits offline.

```bash
pico investigate . --discovery --red-team --source notes.md \
  --question "Do these reports describe independent cohorts?" --preview
```

With a live run, only a proposed answer triggers one additional Claude
step. The first-pass investigators remain blind. A fresh call sees the
question, released sources, anonymous source families, the proposed answer
and alternative arguments. The challenger uses the same pinned model as
one investigator. It contributes no extra independent evidence. Previously
withheld and contradicted decisions stay withheld without another call.

Pico treats the synthesized answer as the target claim. The challenger
selects the most consequential concern within it and supplies a source
ID, exact quote, objection, falsifier, counterfactual, negative control,
category and materiality. Categories cover shared data, confounding,
selective reporting, invalid inference, arithmetic and other concerns.
These fields describe one challenge. They do not prove that the challenger
found every defect. Suggested checks never execute code.

| Observation | Outcome |
| --- | --- |
| Missing reviewer response, malformed fields or unverifiable excerpt | Block and withhold the answer |
| Material challenge without a decisive check | Leave the question open and withhold the answer |
| Advisory concern | Retain the proposal and record the objection |
| Explicit alternative winner ruled out by the existing exact comparison | Retain the proposal and link the calculation |

For example, if the verified rates are A = 12/120 and B = 8/40, an
arithmetic objection of exactly `winner=A` or `winner=tie` conflicts with
the computed winner B. Only these incompatible alternatives on the supplied
values can be refuted by calculation. A material concern about duplicate
participants stays open even when the arithmetic is correct. A verified
quote establishes text presence only. Category, materiality and the
scientific relevance of the proposed controls remain model judgments.

Inspect `challenge` and the graph's `challenge`, `span-challenge` and
`resolution` nodes. An open result retains the original claim and minority
reports for inspection. Use the top-level `status` and `answer` for the
decision. The graph and discovery metadata survive opt-in scientific
memory. As elsewhere, generated text may contain sensitive details.

The red-team option raises the maximum to five logical steps, or eight
with reserve expansion. At three starts per step the respective ceilings
are 15 and 24. Use a fresh checkpoint ID when changing modes. Repeating
the same invocation with its ID retries a failed challenge within the
remaining budget and reuses validated discovery responses.

Run the scripted checks with
`python -m pytest -q tests/test_scientific_challenge.py tests/test_challenge_recovery.py`.
They exercise the decision rules. They do not estimate live error rates.

## Hypothesis laboratory and bounded checks

Use `--discovery --lab PLAN.json` to add an operator-approved, deterministic
laboratory after the last discovery round (and after `--red-team`, if selected).
The laboratory makes **no additional provider calls**. It cannot execute shell
commands, model-written code, repository tests, network requests or physical
experiments. Neither the plan nor the laboratory outcomes enter provider
prompts. The standard provider policy, retry limits and decision gates apply.

For example, select two committed text records containing
`A: 12 withdrawals among 120.` and `B: 8 withdrawals among 40.` with question
`Which group had the higher withdrawal rate?`. Supply this local JSON plan:

```json
{
  "version": 1,
  "baseline": "raw-count",
  "hypotheses": [
    {"id": "raw-count", "answer": "A", "description": "A has higher withdrawal rate"},
    {"id": "normalized", "answer": "B", "description": "B has higher withdrawal rate"}
  ],
  "tests": [
    {"id": "compare-rates", "effort": "low", "operation": "compare",
     "sources": ["S1", "S2"], "predictions": {"raw-count": "a", "normalized": "b"}}
  ]
}
```

```bash
pico investigate . --discovery --lab plan.json --lab-budget 3 \
  --source arm-a.txt --source arm-b.txt \
  --question "Which group had the higher withdrawal rate?" --preview
```

Remove `--preview` to run the ordinary discovery calls and, if they complete,
the laboratory. Inspect the preview's source IDs and `lab.precommit`. The plan
can be a local uncommitted JSON file explicitly selected by the operator. Its
maximum size is 64 KiB. Only the source and reserve records remain selected
from committed files. The plan has a closed version 1 format: 2–8 identified
hypotheses with an explicit baseline, 1–8 identified tests, exactly one
prediction per hypothesis in every test. IDs are lowercase letters followed by
up to 47 lowercase letters, digits, hyphens or underscores. Hypothesis answers
and descriptions, and test quotations, are at most 1,600 characters each.
Distinct hypotheses may make identical predictions on some checks.

| Deterministic operation | Inputs | Prediction |
| --- | --- | --- |
| `compare` | Approved source IDs; exact current question; existing two-group comparison grammar | Canonical lowercase group label or `tie` |
| `count` | Exactly one approved source ID and a nonempty exact string in `quote` | Nonnegative integer (0–24,000), the number of non-overlapping exact occurrences, including zero |

`compare` calculates from the selected records only. Ambiguous or unsupported
comparison inputs yield an inconclusive executed check, consuming a slot
without excluding any hypothesis. The count measures lexical presence only;
absence of a phrase is not proof of absence of a phenomenon. The operator is
responsible for whether the check actually tests the hypothesis. Source IDs
not selected for the investigation are refused. Unreleased reserve records
cannot be tested, even though their versions are bound to the precommitment.

The laboratory ports the categorical selection rule in `Reassessment` (the
existing decision machinery used by #168) to Python rather than starting Node or a
worker: among unexecuted tests that distinguish the remaining hypotheses,
minimize the worst-case number of survivors, prefer lower ordinal effort,
then lexicographic test ID. This is not a probability or expected utility.
Predictions never change in response to an observed result. Incompatible
hypotheses are eliminated from later tests, not deleted from the audit. The
first of these conditions ends optional exploration:

- No survivors (`none_fit`): reopen the question, not invent a replacement.
- Exactly one survivor (`one_consistent`): consistent with the checks run,
  not confirmed. No additional checks run.
- Check budget reached (`budget`): `--lab-budget` is 0–6, default 6.
- No remaining discriminating test on released evidence (`no_useful_test`).
- Selected test repeats the same operation and whitespace-normalized operand
  on the same known source families (`repeated_evidence`): stop before
  executing the duplicate. Renaming a test or a dependent source does not
  yield new evidence. This conservative rule may suppress different
  observations from the same declared lineage.
- A provider/challenge failure blocks the ordinary decision and stops the
  laboratory (`upstream_blocked`).

Even when there is one survivor, a previously withheld decision stays withheld.
A pre-existing proposal stays proposed only if it matches the surviving
hypothesis's exact answer. Otherwise Pico withholds it. A mismatch, exhausted
budget or unresolved rivalry never creates a new answer. Existing source-family
annotations identify potentially dependent records; neither distinct checks
nor distinct family labels imply independent corroboration.

Inspect `lab.proposed` versus `lab.executed` for the difference between design
and observation. Each executed row records source digests, anonymous family IDs,
outcome (or null), an evidence digest, survivors and newly failed hypotheses.
`lab.survivors` and `lab.failed` retain cumulative results. The graph links
hypotheses, proposed checks, actual checks and sources. Opt-in scientific memory
retains this graph and the laboratory disposition, without copying plan quotes.

Use a new `--run-id` for a new plan. Before the first provider dispatch, Pico
validates and copies the plan and computes `precommit_sha256` from the exact
plan, approved source hashes, question hash and budget. The private journal
commits this object and each executed observation. Resuming verifies the
precommitment and deterministic execution history against the unchanged source
versions and original predictions; interrupted pure checks may be recomputed,
without adding slots or dropping failed alternatives. A changed plan, budget,
source packet or invalid stored observation blocks replay. These digests detect
changes; they do not authenticate the writer. An operator could have seen the
source bytes before authoring the plan: this is a pre-dispatch commitment, not
evidence of prospective human preregistration or a genuinely blind experiment.
The plan and checkpoint, including hypothesis text and quotes, are sensitive
local plaintext.
For matched offline gate controls across all four modes see
[the integrated investigation benchmark](../benchmarks/investigation/README.md).
The laboratory can reduce wrong definitive proposals by withholding them, but
can also suppress correct proposals. A surviving rival is not automatically
promoted, and the red-team gate cannot be bypassed. Calibrating that trade-off
requires independently reviewed held-out cases and later authorized live tests.
