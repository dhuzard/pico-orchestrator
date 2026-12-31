# Integrated offline investigation controls

Run from the repository root:

```sh
python benchmarks/investigation/run.py > /tmp/pico-investigation.json
python benchmarks/investigation/run.py --reverse > /tmp/pico-investigation-reverse.json
python -m pytest -q tests/test_investigation_benchmark.py
```

This is a deterministic implementation/replay check, **not an evaluation of
model quality**. The production investigation, discovery, challenge and
laboratory gates receive fixed synthetic provider reports. There is no live
option, provider initialization, token estimate or paid call.

Eight matched cases span quantitative comparisons, coding contracts, writing
and ambiguous clues. Each arm gets identical approved sources, question and
scripted reports. The laboratory also gets an operator-authored precommit plan,
which is never sent to independent investigators. Fresh callbacks are used for
each arm and arm order rotates across cases. Reverse the order to check for
cross-arm contamination. The scoring key is read only after the dispatches.
The script is deliberately imperfect: it includes wrong proposals, a correct
minority, false criticism, advisory criticism that misses material errors,
non-discriminating observations, no matching prediction and a zero-check budget.

The report counts correct proposals, wrong proposals, appropriate abstentions,
unanswered answerable cases and blocked runs separately. Paired gains/losses use
correct proposals or appropriate abstentions as the acceptable decisions;
replacing a wrong answer with abstention when the answer is known is not a
correct answer. False criticisms raised (any validated challenge on a designated false control) and unresolved (false withholding) are separate. Appropriate abstention means withholding a conclusion, not resolving a scientific null. A missed
material error is an incorrect proposal on a scripted material-error case.
Model calls are only **scripted callback invocations**. Deterministic lab checks
are separately counted. The key and plan sentinels are checked across all callbacks. First-pass cardinality and prompt digest equality are checked across
discovery, challenge and laboratory; exact packet projection is checked separately from sentinel leakage in these cases. No implication of
external data separation or actual provider anonymity follows.

These eight public synthetic controls have no held-out statistical validity.
Exact quote counts and arithmetic are narrow observable tests, not evidence
of meaning or causality. More diverse frozen evaluation cases, an independently
curated held-out set, and operator-approved pinned-model evaluation are needed
before any empirical quality or calibration claims. The existing adaptive
controls remain separate comparisons and should still be run.

## Reference control result

The checked-in scripted run produces these eight-case decision counts:

| Arm | Correct answer | Incorrect answer | Appropriate abstention | Unanswered answerable | Callback calls | Lab checks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Existing | 3 | 4 | 0 | 1 | 32 | 0 |
| Discovery | 3 | 4 | 0 | 1 | 32 | 0 |
| Challenge | 2 | 4 | 0 | 2 | 39 | 0 |
| Laboratory | 1 | 0 | 2 | 5 | 39 | 6 |

The laboratory has two gains and two losses relative to existing; four incorrect
proposals are withheld, but two formerly correct proposals are also withheld.
The challenge produces two designated false criticisms, one unresolved. This
is deliberate evidence of the gate's conservative trade-off, **not an accuracy
improvement** or an estimate of real challenge error rates. All first-pass
payload comparisons match across experimental arms, with zero observed sentinel
or packet violations. No live performance target has been met.
