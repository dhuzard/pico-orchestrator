# Personalize a Pico checkout

Run `pico run .` and open `/pico`. The menu shows the active team, current
preset and number of linked repositories. **View settings** lists the effective
instructions, next launch defaults, review priorities and shortcuts. No project
initialization or edits to tracked files are needed.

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
