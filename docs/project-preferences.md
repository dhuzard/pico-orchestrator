# Personalize a Pico checkout

Run `pico run .` and open `/pico`. The menu shows the active team, current
preset and number of linked repositories. **View settings** lists the effective
instructions, next launch defaults, review priorities and shortcuts. No project
initialization or edits to tracked files are needed.

## Get a recommendation

In Pi, `/initialize` suggests a mode after normal repository setup. Include a goal
if you already know the next task. Choose a default to save it or press Esc to
leave the preferences unchanged. In auto mode Pico keeps an existing default
without asking again if the recommendation matches or the evidence is weak.
The setup files remain in place. In a shell,
`pico init .` prints its recommendation without saving a preset.

To preview the recommendation without running setup or launching a model, use
the following commands in the target checkout.

```sh
pico configure . --suggest
printf '%s\n' "Compare competing explanations for the clue" | pico configure . --suggest
printf '%s\n' "Fix the CSV export and add a test" | pico configure . --suggest --json
```

An explicit `/orchestrate --preset hunt <objective>` selects Hunt for that request.
Otherwise, specialized commands like `/audit` guide the choice first. Pico checks
the objective for English and French signals, then falls back to the project default
or local evidence. Initialization checks the project before falling back to an old
default. For example, a puzzle repository can suggest Hunt while a request to
repair its exporter uses Coding. Opus and Neon get the corresponding review
questions unless you set their individual priorities.

The local rules sample up to 256 top-level directory entries and the first 2 KiB
each of a README and a METHOD or METHODS Markdown file. The prompt check uses up
to 8,192 characters. Unfamiliar wording and mixed projects can give weak suggestions.
Pico sends no extra model requests for recommendations. The mode cannot change
provider selection, review requirements, linked repository access or delivery limits.

## Choose when to ask

Open **Mode guidance** in `/pico` or use `pico configure . --guidance auto`.

| Setting | Interactive workflow behavior |
| --- | --- |
| `auto` (default) | Apply a suggested mode for this task. Ask for clarification on vague or conflicting objectives. |
| `ask` | Offer the four modes before each workflow. |
| `suggest` | Show the suggestion, keep the current settings and skip the mode dialogue. |
| `off` | Use saved settings silently. |

For a short follow-up like `/orchestrate Keep going` or `/orchestrate Poursuis`,
auto mode reuses the working style of the last settled direct workflow in this
session and checkout. Local and draft ceilings also apply to subsequent direct tasks in
the same active Pi session and checkout, regardless of phrasing. Use a fresh
session to lift a temporary restriction or a saved delivery limit for persistence. This is a new request,
not a recovery command for an interrupted run. A new concrete objective gets
its own assessment. The lead checks the goal against the conversation and the
project, with the user's request taking priority over the suggested style.

For a task with a supplied objective, `/orchestrate-auto` and an explicit
`--preset` skip mode and clarification dialogs. Headless launches never open
these dialogs. In ordinary interactive chat a suggestion leaves the message in
chat. Pico may request clarification before sending a vague prompt. Esc returns
the draft for editing. Neither the hint nor the reply launches a workflow.

## Give feedback

After a guided workflow settles, Pico offers feedback without waiting for a reply.
It skips repeated invitations when consecutive workflows use the same style.
Open `/pico` → **Give feedback**, choose the mode that would have fit and select
what to remember. A correction applies to a whole category of prompts in this
checkout. For example, `pico configure . --prefer hunt research` maps future
Hunt suggestions from prompt text to Research. Explicit one-time choices and
specialized commands retain priority. Saving a project default instead affects
requests without a clear signal.

Only the selected mode names are stored for corrections. Prompts and clarification
text stay out of the preferences file unless you explicitly save a shortcut.
Normal Pi conversations and workflow requests still include the user's messages.
Use **Forget mode corrections** or `pico configure . --clear-feedback` to remove
these corrections while keeping the rest of the profile.

## Save a workflow

```sh
pico configure . --preset research --trio --thinking high --language English \
  --instructions "Quote the source path and distinguish measurements from assumptions." \
  --opus-focus "Challenge selection bias and alternative explanations." \
  --neon-focus "Check units and transformations against source records." \
  --save reproduce "Reproduce the strongest result and test one negative control."
pico configure .
pico run .
```

Type `/pico reproduce`. Review the objective in the editor, adjust it if useful
and press Enter. Saving or loading the prompt never submits it. A shortcut stores
one objective as text. It cannot run a shell command or grant publication rights.
Use `pico configure . --forget reproduce` to remove it.

| Setting | Effect |
| --- | --- |
| `--preset coding` | Focus on implementation and tests. Opus checks logic and Neon checks interfaces. |
| `--preset hunt` | Reproduce clues, compare rivals, test coincidences and document rejected leads. |
| `--preset research` | Separate observations and interpretations. Check confounding, provenance and units. |
| `--preset audit` | Rank reproducible findings and verification steps. Use `/audit` for diagnostics or `/audit --fix` for local repairs. |
| `--language` and `--instructions` | Guide the lead on the next workflow command. |
| `--opus-focus` and `--neon-focus` | Override the preset's extra question for that reviewer. Both still review the same evidence without tools. |
| `--trio` and `--standard` | Choose the next interactive launch. Explicit `--trio` or `PICO_PROFILE=trio` takes priority. |
| `--thinking` with `low`, `medium`, `high` or `xhigh` | Set the trio Codex lead's requested thinking level at launch. Worker routing stays under policy. |
| `--delivery local`, `draft` or `policy` | Limit direct delivery. The most restrictive of this limit, the command and repository authority applies. |

A preset supplies guidance for the current objective. It cannot turn a read-only
task into an implementation request. With `policy`, a repository without a
delivery policy still runs locally. Use `--delivery local` for private results.

Changing presets keeps your explicit overrides. Pass an empty string, such as
`--opus-focus ""`, to restore that preset's default. To use a newly selected
trio, restart with `pico run .`. Pico will stop a workflow if a saved trio is
missing from the session. Headless execution and workspace schedulers continue
to use their own explicit profile, budget and permission settings.

## Work with specific repositories

```sh
pico configure . --link ../source-notes --link ../measurements
pico configure . --unlink example/measurements
pico configure . --workspace ../workspace.yaml
pico configure . --clear-links
```

Run each command as needed. A link tells the parent to use a checkout as
read-only evidence. Pico checks its Git identity and records its current HEAD
in the next workflow prompt. The parent can cite committed content by repository,
commit and path. A workspace import replaces the references with the other
repositories in a validated manifest and retains their pinned revisions. Import
again after changing the manifest. The target must belong to that workspace.

Reference paths and instructions enter the lead's context. Include evidence
only from sources approved for the active providers. A link supplies context
and conveys no worker or publication authority. Pico communicates that boundary through instructions.
Operating system access stays unchanged. For changes in multiple projects, use
[workspace planning and scheduling](../README.md#schedule-a-workspace-across-repositories).

## Inspect or reset

```sh
pico configure . --json
pico doctor .
pico configure . --reset
```

Pico stores a private JSON file under
`$XDG_CONFIG_HOME/pi-coding-orchestrator/projects` (usually
`~/.config/pi-coding-orchestrator/projects`). The key is based on the resolved
Git common directory. Worktrees share settings and separate clones have their
own. Keep credentials out of instructions and prompts. `pico doctor` shows a
summary without prompt text.

For multiple GitHub remotes on the target, pass `--repo owner/name` to both
`configure` and `run`. For a reference checkout with a fork and an upstream,
use `--link example/source=../source` to select its identity. If a link moves or its identity changes, use `--unlink owner/name` and
then link the new checkout. If the target identity changes, inspect its remotes
before using `--reset`. Resetting removes only this checkout's personal settings,
saved objectives and reference links.
