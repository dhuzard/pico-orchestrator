# Work modes for captain decomposition

`task_type` names the dominant kind of task. When a work mix affects
decomposition or delegation, `work_profile` records **how much
of each kind of work** the task requires, so the captain can decide whether to
keep it together or split it into dependent tasks before routing. It is a task
demand profile, not a model capability score.

| Mode | What it measures |
|---|---|
| `search` | Finding and checking relevant code, tests, interfaces, history, and decisions across the repository. |
| `analysis` | Diagnosing causes, reconciling evidence, defining contracts, and comparing design choices. |
| `writing` | Producing a specification, documentation, review explanation, or other prose artifact. |
| `implementation` | Changing code, configuration, or other executable artifacts. |
| `verification` | Designing and running tests, checking invariants, and independently reviewing results. |
| `coordination` | Sequencing dependent tasks, integrating work, and keeping several worker scopes consistent. |

Score each mode from **0 to 10**. Zero means the mode is absent. For a mode
that is present, use these shared anchors, then choose the nearest integer:

| Score | Demand anchor |
|---|---|
| 1–2 | One short, well-bounded action with an obvious result. |
| 3–4 | A local task with established patterns and a few checks. |
| 5–6 | Several related files or decisions; requires deliberate investigation or iteration. |
| 7–8 | Multiple layers or competing evidence; needs sustained reasoning and explicit verification. |
| 9–10 | Repository-wide or exceptional work with many coupled decisions and a long execution horizon. |

The score describes the **amount and difficulty** of that mode, not how
uncertain the intended behavior is. A clear but large migration can have low
ambiguity and high implementation, verification, and coordination scores. An
unclear one-line requirement can have high ambiguity and low implementation
demand. Failure cost and owner authority remain separate constraints.

## Captain decision loop

1. Inspect enough repository context to identify outputs and dependencies.
2. Classify the task's dominant `task_type` and ambiguity score. Add
   `ambiguity_assessment` for scores 4–10 and `work_profile` when the work mix
   affects decomposition. State the evidence behind unusually high scores.
3. Split a mode into its own task when it has a distinct deliverable, changes
   the contract for later work, needs independent review, or benefits from a
   fresh context. For example, search for conflicting API contracts can
   precede specification, which precedes implementation and verification.
4. Give each resulting task a bounded goal, acceptance criteria, dependencies,
   and write scope. Run `route_task` for **each** task. It selects the approved
   family, capacity tier, and execution plan; the captain schedules ready tasks
   and provides their context packages.
5. Check results and reclassify if discovery changes the task. Do not bypass
   required reviews or give workers a decision reserved for the user.

Example decomposition:

| Task | Search | Analysis | Writing | Implementation | Verification | Coordination |
|---|---:|---:|---:|---:|---:|---:|
| Locate the existing data contract | 7 | 4 | 2 | 0 | 2 | 1 |
| Resolve conflicting contract evidence | 4 | 8 | 5 | 0 | 3 | 2 |
| Implement the agreed contract | 2 | 4 | 0 | 7 | 5 | 3 |
| Independently verify the result | 3 | 6 | 3 | 0 | 8 | 1 |

These are rubric examples, not calibrated model thresholds. The current router
records `work_profile` but does not use its scores to select a model. The next
calibration step is to evaluate exact worker configurations by mode, role,
reasoning effort, and task horizon. Only measured capacity should turn these
scores into additional routing guards.

## Adaptive starter

New direct `/orchestrate` and `/orchestrate-auto` objectives use a local planning
pass with auto or ask guidance. Suggest and off skip it. Recognized session
continuations retain the existing objective. The four saved presets still
control project style. The starter can combine responsibilities within them.

| Example objective | Suggested division of work | Decisive check |
|---|---|---|
| Draft a clinical trial abstract | Editor and methods reviewer | Trace numbers to the source and challenge causal language |
| Fix a parser bug | Focused engineering task | Reproduce the failure and test boundary inputs |
| Brainstorm explanations for conflicting clues | Generate rivals before evaluation | Specify a prediction that separates the alternatives |

The starter uses English and French keyword rules. It ranks up to three active
tools (including MCP tools exposed through Pi) and three skill commands by
name and description overlap. Common mutation verbs are filtered from tool
names as a heuristic. Only names enter the shortlists. An empty list means no
match and null means discovery failed. Metadata can be wrong or misleading.
The lead checks real availability, relevance and authorization after parent
status and revises the plan as evidence arrives. Discovery cannot establish
that an MCP server is reachable or that a skill will run.

The starter adds no provider call. It suggests responsibilities and appends
bounded priorities to the existing Opus and Neon review instructions when
space permits. It cannot enable trio, assign a model, bypass routing, enforce
source quality or change delivery. A proposed check is not evidence that the
check ran. Offline tests cover planning and handoff. Comparative performance
and scientific accuracy remain unmeasured.

## Reassessing an optional agent

For consequential or disputed decisions, or before adding optional workers,
the starter asks the parent to call `orchestration_record` with `action: "assess"`
after successful status. Routine work can skip this step. Keep one pivotal
assumption in focus. For example, a trial summary might begin with this
assessment using synthetic labels.

```json
{
  "action": "assess",
  "assessment": {
    "revision": 0,
    "assumption": "Loss to follow-up is balanced across arms",
    "test": "Compare missing outcome counts and denominators by arm",
    "required": ["counts", "missing_data", "trial_design"],
    "covered": ["trial_design"],
    "direct": ["counts"],
    "candidates": [
      {
        "role": "statistician",
        "expertise": "missing_data",
        "check": "Evaluate sensitivity to differential dropout",
        "impact": "high",
        "likelihood": "medium",
        "overhead": "low",
        "available": true
      }
    ]
  }
}
```

The next action is `check_direct`. Suppose a source table shows 12 versus
2 withdrawals with equal denominators. Submit the full assessment at revision
1 with counts covered, no remaining direct check, an assumption about possible
attrition bias and a new sensitivity test. Include this evidence object.

```json
{"ref":"table-1","observation":"12 versus 2 withdrawals in equal arms","outcome":"contradicts"}
```

The earlier assumption is retired. The statistician is now a candidate for
routing. The imbalance alone cannot establish the size or direction of bias.
If no qualified resource is available, mark availability false and report
the unresolved gap. A model identifier alone cannot establish expertise.

### Interpreting the result

- Rate each optional agent against the best simpler alternative. The lead
  supplies low, medium or high judgments for decision impact, likelihood of
  useful new evidence and overhead. The smaller of impact and likelihood
  must exceed overhead. This conservative heuristic has no probability,
  monetary or measured accuracy interpretation.
- Already covered expertise, direct checks, unavailable agents and redundant
  checks are discounted. Pico considers all eligible subsets (at most 256).
  It maximizes distinct gaps covered by distinct checks, then prefers more
  high-margin roles. Expertise and normalized check order precede role names
  in ties. A role name can distinguish equivalent assignments only. The result gives reasons per role and changes in expertise coverage.
  Only the existing router and preflight authorize execution. Mandatory
  reviewers and integration checks remain mandatory.
- Verified packet identity links trio findings or insufficient reviews to a
  pending review indicator in status. Verify the substance before assigning
  an outcome. A finding alone does not disprove an assumption.
- Each accepted update needs a fresh reference and observation pair. A
  contradiction requires both a different assumption and a new test. An
  inconclusive test requires a different check. Fingerprints normalize case, whitespace and final punctuation. The lead remains responsible for source verification,
  semantic duplication and the honesty of coverage and availability claims.
- End optional exploration when the decision is settled, the budget runs
  out or the sixth assessment is reached. Report outstanding gaps. Assessment
  state is advisory. On verified same-session parent resume, read status
  for the revision, required and covered expertise, review flag and pending
  test. The session marker stores fingerprints and short labels. Reopen
  primary evidence to recover the substance. A new parent starts fresh. Tool calls can
  appear in Pi session history. Use short non-sensitive references and
  observations, never raw records or private reasoning.

### Evidence and capabilities

Bind `source_digest` to a SHA-256 manifest when available. The caller supplies
this value. Changing it clears rival predictions and requires empty coverage.
Keep all required expertise on updates. Candidate `needs` lists mandatory
capabilities such as `tool:mcp__papers__search` and `skill:statistics`.
The parent checks declared dependencies against active tool and skill names
at assessment time. Availability of a name does not establish credentials,
scope, successful retrieval or permission to delegate. Undeclared dependencies
and the accuracy of reported coverage remain the lead's responsibility.

Recognized source-only requests (for example “use only supplied papers”)
restrict parent tool dispatch to local read, grep, find, ls, route assessment
and recorder status, assess and finish. The restriction persists on resume.
It blocks shell, external connectors, workers and delivery. It is a conservative
prompt rule, not process isolation or a file allowlist. Check the actual
requested scope. Local execution requiring a shell is unavailable in this mode.

For competing explanations give each candidate test an ID, effort and one
categorical prediction per rival, including a simple baseline. For example

```json
{"experiments":[{"id":"boundary","effort":"low","predictions":[
  {"hypothesis":"inclusive","predicts":"present"},
  {"hypothesis":"exclusive","predicts":"absent"}]}]}
```

This is a fragment of an assessment. Pico minimizes the largest possible
surviving group, then effort, then ID. A test with identical predictions
is ignored. Supply `"observed":{"id":"boundary","outcome":"absent"}` with
fresh evidence on a later revision. An unexpected category can leave zero
survivors. One survivor only establishes consistency with supplied predictions.
Use deterministic categories for this feature. No probability model or
automatic experiment execution is implied.

### How the starter interprets deliverables

The starter looks for action and artifact pairs within English and French
clauses. Editing a workflow file calls for engineering checks. Editing a guide
about that workflow calls for editorial checks. Asking for both combines the
responsibilities. A test plan can be written and critiqued without authorizing
a code change. The existing preset controls project style independently.

These are bounded language heuristics. Scope, negation, unusual vocabulary
and long mixed objectives can still be misread. The lead checks the plan
against the full request. Only existing lifecycle controls govern execution.
