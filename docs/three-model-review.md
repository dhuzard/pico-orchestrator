# Three-model review

The optional `trio` profile puts the repository work on Codex. Each routed task also gets two independent checks of one candidate. Enabling this profile sends selected code and task details to Anthropic and Google as well as using OpenAI. Use it only on repositories where all three services are approved.

For source-first work, see [independent investigation](independent-investigation.md).
A peer BLOCKER on an implementation now requires repair and fresh review before integration.
Read-only audits can complete by reporting unresolved defects.

## Start a run

Use Node 24, the normal [Pico prerequisites](../README.md#prerequisites), a current Pi installation with `pi-subagent-workflows`, Claude Code 2.1.354 or newer, and [Antigravity CLI](https://antigravity.google/docs/cli/headless/). The development lockfile uses Pi 1.11.0. Updating this checkout does not update a global `pi` executable.

1. In Pi, use `/login` for OpenAI Codex with ChatGPT. Check that `pi --list-models gpt-6.3-astra` lists `openai-codex` and that the model is allowed by the subagent model scope.
2. Run `claude auth login` with the subscription account. Check `claude auth status --json` locally and look for Opus 5.6 in Claude Code's `/model` picker. Keep account output private.
3. Sign into `agy` with the intended Google AI account. Check for the exact `gemini-4-neon-high` slug in `agy models`. The [consumer access change](https://developers.google.com/gemini-code-assist/docs/deprecations/code-assist-individuals) affects the old Gemini CLI. [Google's catalog](https://antigravity.google/docs/models/) lists eligible plans for Neon.

From a checkout containing this change, inspect the effective configuration, run the local diagnostics, and then open Pi.

```sh
PICO_PROFILE=trio python3 tools/model_profiles.py show
PICO_PROFILE=trio python3 tools/doctor.py ../target-repo
bash scripts/run-local.sh ../target-repo --trio
```

In Pi, a useful first exercise on a disposable, non-sensitive repository is the following read-only request.

```text
/orchestrate Review one small parser and its tests for missing handling of empty input. Cite the branch and the smallest decisive test. Do not edit files or publish anything.
```

This exercise consumes real usage. Inspect the returned model identifiers, both review results, their matching packet digests, the decision and the observed usage. The offline tests use simulated responses. A passing doctor check cannot establish model entitlement or remaining quota.

With an updated installed launcher **and** runtime, use `pico run . --trio`. Place `--trio` before `--repo` with the local script. For headless runs export `PICO_PROFILE=trio` before `pico exec start` and retain it on resume. A run cannot switch profiles on resume. Unset the variable for the default headless profile. For an interactive checkout with a saved trio, also choose `pico configure . --standard`. Do not combine trio with API-budget or benchmark launches.

For a direct `/orchestrate` or `/orchestrate-auto` request, a repository
without `.pi/autonomy.yaml` runs in local mode. The same two reviews apply
to requested scripts, tests and reports. Pico can finish on a local branch
without setup, publication or a second approval.

## Claude temporary directory on Linux and WSL

If Claude reports that `/tmp/claude-1000` belongs to UID 0, the CLI stopped during
startup. This error cannot determine whether your account has Opus access. Pico
gives each native Claude probe, worker, auditor and Opus review a private temporary
parent. It removes its own directory after the process exits. Existing directories
under `/tmp` are left alone.

For a separate manual Claude check, or if `pico doctor .` reports `FAIL claude_temp`,
choose an existing writable parent on the Linux filesystem.

```sh
export CLAUDE_CODE_TMPDIR="$(mktemp -d "$HOME/.claude-tmp.XXXXXXXX")"
claude auth status --json
```

A login check uses no model inference. A real review is needed to verify model
access. [Project preferences](project-preferences.md) can remember the trio
for a specific checkout and tailor the two review questions.

## Who does what

| Role | Model and runtime | Responsibility |
| --- | --- | --- |
| Lead and producer | `openai-codex/gpt-6.3-astra` via Pi | Plan, read the repository, implement, run tests, reproduce disputed findings, repair and summarize. Only the producer can edit when authorized. |
| Independent logic review | `anthropic/claude-opus-5-6` via `claude -p` | Try to falsify the implementation. Look for an overlooked state, permission boundary, error path or regression. |
| Independent contract audit | `google/gemini-4-neon-high` via `agy` | Follow a value across interfaces. Check schemas, callers, compatibility and whether the tests actually exercise the acceptance criteria. |

The route name still identifies the original risk decision. Inspect `execution_profile`, `execution_plan` and `backend_bindings` for what runs. A route that requires a separate Codex specifier or reviewer keeps each in a fresh context. The same models apply across capacity tiers. These are engineering choices, including the provisional ambiguity ratings in the policy.

After production, the lead calls `review_packet` with evidence and verification. Include the relevant diff or analysis, changed paths, invariants, test results and important omissions. Pico adds the goal, acceptance criteria, scope and a checkout digest. Both reviewers get that same frozen packet in fresh processes with different questions. They can run concurrently. Neither sees the other's response.

Each report gives coverage, a verdict and at most five findings with location, evidence and a way to test each one. An incomplete report, tool use detected in the Gemini stream, missing backend, malformed output, timeout or model mismatch cannot satisfy a review step. A finding is a request to investigate. The lead tests the smallest counterexample before deciding what to change.

## Fixing findings without restarting the task

Use `/audit --fix src/parser` to request an audit followed by local fixes and commits within that scope. The same leading flag works with `/quick-audit`, `/audit-backend` and `/audit-frontend`. A plain audit asks for findings. An audit worker stays read-only. The lead routes a separate implementation task for confirmed defects when authorized. For a known problem, use `/orchestrate-auto Fix parser regressions and run the parser tests`.

1. Once all reviewers finish, the lead can send an in-scope repair back to `codex_worker` with its original label and bound worktree. The task, specification and prior usage stay on record. A repair needs no new route or second user approval. A scope or risk change still requires routing.
2. The worker fixes and retests. Pico discards the old decision and requires a new packet and every required review of the revised code. Repeating a repair without changing the candidate stops the loop.
3. When both peers report `clear` and the route needs no additional Codex reviewer, Pico records the decision automatically. Otherwise the lead records `review_synthesis` with the checks that resolved any disagreement. Unresolved blockers mean a partial or blocked result.

The target's `limits.repair_attempts` in `.pi/autonomy.yaml` sets the number of additional in-place repairs per task at run start. The default is five when there is no file. Existing targets keep their configured value. Zero disables in-place repairs. A malformed policy grants none. Each round consumes provider quota. Other budgets still apply. The flag grants no remote writes, merges or deployments.

## Cost, privacy and limitations

- The lead sends at most 24 KiB of serialized evidence per review round to each reviewer. Each invocation accepts a one-turn result, with a four-minute process timeout and 1 MiB output limit. These limits exclude provider system instructions, caching and reasoning. They do not guarantee a token ratio, price or quota. Keep tasks coherent. Splitting one change unnecessarily multiplies the two reviews.
- Pico checks Pi OAuth, checks Claude Code subscription authentication, and pins the local review executables. It filters inherited API keys from reviewer subprocesses and never requests a cheaper model on failure. [Claude documents how headless usage is charged](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan). Local account settings, optional overage billing, provider-side model selection and actual entitlement remain outside Pico's control.
- The lead selects evidence. A checkout digest detects subsequent drift but cannot prove completeness or fidelity of selected excerpts. Exclude secrets, personal data and confidential logs. The credential filter catches only some patterns. Provider sessions and Pi transcripts may retain submitted text. Pico's peer activity records store digests in place of excerpts.
- Claude runs without tools. Gemini uses [plan mode](https://antigravity.google/docs/cli/modes/), a [structured output schema](https://antigravity.google/docs/cli/headless/), the terminal sandbox flag where supported and a fresh temporary working directory. Tool events invalidate the result. These controls do not isolate the whole host. CLI login state and host configuration remain accessible. Use a dedicated account or environment for untrusted projects.
- Pico checks that the steps ran and the decision was recorded. A green run cannot prove that the lead judged every finding correctly. Existing permission, manual approval and integration rules still apply.

## Evidence and how to calibrate

The [Astra](https://openai.com/index/introducing-gpt-6-3-astra/), [Opus](https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6) and [Neon](https://blog.google/innovation-and-ai/models-and-research/gemini-models/introducing-gemini-4-neon/) releases describe coding and reasoning performance on different evaluations. They do not establish an optimal division of labor for Pico.

Two preprints informed the design. [SWE-PRBench](https://arxiv.org/abs/2603.26130) found value in concise structured inputs in its review benchmark. [Adversarial Review](https://arxiv.org/abs/2608.18167) studied structured disagreement over a fixed artifact. Pico uses parallel reviews to save a round trip. Neither study tested this configuration.

To choose the better assignment, freeze a sample of historical patches with known regressions and clean controls. Keep the fixes hidden. Compare Codex alone, both independent reviews and the same two prompts swapped between reviewers on identical evidence. Blind the adjudicator to model names, reproduce findings with tests and deduplicate by root cause. Report confirmed unique defects, false positives on clean changes, missed defects, incomplete reviews, wall time and observed usage per provider. Treat unavailable usage as missing. Compare paired outcomes by patch before changing the policy.
