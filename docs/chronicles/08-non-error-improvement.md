# 8. Learning from Successful Runs

English · [简体中文](../zh-CN/chronicles/08-non-error-improvement.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*Non-Error Self-Improvement and Re-Testing Yesterday's Wisdom*

If we sorted our incident investigations by tool errors, the faster of these two successful runs would get our attention first. We would miss a good reason to read the other one.

On 18 December 2026 we used Ergora `12e7a189` to investigate a frozen incident at `8fa1c5b4`. The authors got the same source tree and task. Both identified **3/3 supported mechanisms** on the first attempt, with no extra citation hints.

| Observation | Gemini xhigh | Codex xhigh |
|---|---:|---:|
| Elapsed seconds | 833.243489 | 412.986423 |
| Tool calls | 183 | 132 |
| Failed calls | 0 | 4 |
| Resolved references | 42/42 | 35/35 |
| Markdown bytes | 30,097 | 10,478 |

The four failures were directory listings. The zero-error report repeated evidence across its analysis and recommendations. More seriously, when we fed the embedded proposals to the real parser, Gemini's placeholder for the incident group failed a digest check. Codex passed that field check. Neither had a host-sealed group of incidents, so neither proposal established permission to proceed.

Both authors used reads and searches. Neither used `outline`. Was a declaration hard to find, or was plain search already enough? One observation per author cannot tell us. Counting unused tools as mistakes would create an incentive to call them for show.

## Start with a successful trace

On 20 December, `98ad2232` exposed three [read-only views](../design/interfaces-governance-and-rsi.md). That sequence of questions became a useful way to study non-error self-improvement.

1. **Where does time go?** `ergora exp telemetry` groups by workflow and scale. Pending runs count in the completion denominator. Wall-time percentiles use available samples. Keep native cache accounting in mind before comparing token totals.
2. **Where did the interface get in the way?** `ergora exp audit` surfaces bursts of tool errors, denials even in completed work, incomplete receipts and grants without observed use. Check whether the branch ran and the instrumentation worked before proposing to remove a grant.
3. **What did the actor actually do next?** `ergora exp trajectories` points back to individual runs, including successes. Follow the reads before a repeated edit, the handoff before a pause and the check that supported the final claim.

All three return `execution_authorized: false`. They give us leads. They cannot rewrite a Skill, grant a tool or promote an experiment.

## What a successful run can hide

**Context rot.** A constraint can be present in the delivered history yet absent from the next decision. Chroma's [July 2025 retrieval experiments](https://research.trychroma.com/context-rot) found degradation inside nominal context limits, including cases where orderly distractors were harder than shuffled text. That study didn't diagnose these runs. Replay a coding task with full and scoped histories, move the crucial fact among plausible distractions, and score whether the final patch respects it.

**Patch stacking.** The [writer notice](../../src/ergora/autopilot/prompts/_patch_history.py) looks back through immediately preceding consecutive rounds. It requires a matching completed capture, net growth in the file and a reference to that path in revision feedback each round. It shows additions and deletions. A growing regression test may be exactly the right repair. A growing chain of special cases may point to a missing shared owner. The author can explain or simplify either one.

**A check that never reached the failure.** A passing CPU test can leave GPU dispatch unexercised. A faster timed interval can leave work in warmup. Ask which evidence would change the decision before adding another test or asking the operator to approve another pause.

## When should advice expire?

When the model, effort setting or client changes, rerun matched tasks on frozen inputs and equal budgets. Compare one strong reviewer with a panel, full packets with balanced subsystem slices, and continuous execution with optional planning. Separate the time lost to malformed JSON from time spent waiting for tools. Count delivered causes, false positives, accepted gains and operator interventions alongside latency and cost. Try removing the advice on held-out tasks.

If the shorter prompt loses a real defect, put the missing fact back. If a new client reliably supplies it, delete the reminder. What survives those changes is the need for permission, original evidence, comparable work and independent judgment. That distinction takes us back to [the first question in this series](01-trusted-core.md). What must the host still know when the agent is gone?
