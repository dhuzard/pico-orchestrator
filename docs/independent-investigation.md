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
