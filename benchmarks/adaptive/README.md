# Does structured reassessment improve the final decision?

Run the offline negative control from the repository root with Node 24, npm ci
and the Python development requirements installed.

```bash
python benchmarks/adaptive/run.py > /tmp/pico-adaptive-control.json
python -m pytest -q tests/test_adaptive_benchmark.py
```

This uses the production assessment schema, state machine, investigation and
quote validators. It never authenticates or requests a model by default.
The scripted response always chooses A. Both conditions should score three
correct in eight pairs, with zero discordance. A separate positive control
changes only the adaptive answer to demonstrate detection in either direction.
Neither control estimates real model quality.

## Paired protocol

1. Eight frozen synthetic cases present an initial source followed by an
   update. They cover software behavior, trial interpretation, provenance,
   writing and competing clues. A fresh Codex call proposes a choice and
   test. Another assesses the update against that draft. These two responses
   are shared within the pair. Neither sees the answer key.
2. Run two revisions of the real Reassessment class in a clean Node process.
   Each case starts with a direct check and one fixed eligible specialist
   profile. A supported update marks the check covered for this experiment.
   A contradiction reopens the assumption. Inconclusive evidence requires
   a different test. This mapping is experimental. A provider's judgment
   is not ground truth. Rejected transitions stop the run and stay unscored.
3. Both conditions get identical sources, task, provisional answer, evidence
   classification, old and new tests and possible specialist check. Only
   adaptive receives the structured decisions and corresponding instruction.
   Each arm uses fresh independent Codex, Claude and Gemini reviews, then
   Codex synthesis. Alternate which arm goes first across cases. No extra
   worker can be launched by the advice. This isolates the incremental
   feedback package with team size fixed. It cannot establish the value
   of changing fan-out, MCP choice, model assignment or an entire Pi run.
4. Score after all calls, with the key outside the model payloads. A and B
   are substantive answers. U means the evidence supports indeterminacy.
   An open report, invalid choice, contradicted quote or backend failure
   is not a scored choice. Inspect each arm's status counts alongside the
   complete pairs. Stop after a provider or validation block. Never infer
   zero accuracy from absence of observations.

The primary contrast is adaptive-only correct minus static-only correct on
complete pairs, reported as a count. Also inspect gains and losses relative
to the shared draft evaluated against the final key. A change can reflect
new information rather than an initial error. Small public cases are for
pilot development only. Use unseen cases and blind expert grading of
explanations before adjusting production weights. Fixed order alternation
does not remove provider drift. The experiment is not an equivalence test.

## Optional subscription experiment

Requires explicit opt-in, the three configured CLI subscriptions and a
private output destination. Use a clean checkout. The command can consume
80 nominal calls (48 Codex, 16 Claude, 16 Gemini) plus transient retries.

```bash
mkdir -p "$HOME/.local/state/pico-benchmark"
umask 077
PICO_REAL_BENCHMARK=1 python benchmarks/adaptive/run.py --live --run-id adaptive01 > "$HOME/.local/state/pico-benchmark/adaptive01.json"
```

Run the output redirection outside your tracked work or use a private path.
Use the same ID only to recover an interruption. Validated steps reuse the
investigation journal and are bound to code, cases, key, revision, model
configuration and prompts. Use a fresh ID for a new comparison. Provider
budget configurations are refused as in the underlying subscription pilot.
A missing provider blocks the experiment. No fallback or implicit install.

Reports contain synthetic sources, model outputs and usage where observed.
Shared planning costs are reported separately. Token totals are null on
missing usage, failures, retries or reused calls. Times are observed stage
times for this invocation. Resumed or partial runs cannot establish full
fresh-run cost. The revision and file hashes identify the treatment.
