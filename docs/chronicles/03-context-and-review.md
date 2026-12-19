# 3. Context and Large Reviews

English · [简体中文](../zh-CN/chronicles/03-context-and-review.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*The 59-File Review That Resisted Slicing*

The auditor had noticed an ordinal mismatch. We could see it in an interim message. Then the clock ran out. Should it count?

We gave it no credit. An operator deciding whether to ship needed a delivered finding with evidence. Letting ourselves finish the auditor's thought after reading the answer key would measure our hindsight.

## Fix the denominator first

We froze a distributed-training change spanning 59 files, with 10,814 lines added and 549 removed. On 18 December 2026 we ran Full, Compact and Triaged at `3338b2e4`, with Codex and Gemini at `xhigh`, neutral requirements and no prior opinions in the packet. We opened an earlier Full review only after the runs stopped. From the combined findings we fixed a population of **10 independently supported runtime causes and two defective test oracles**.

All three saw the same packet. Full assigned architecture, correctness, code quality and test quality to four specialists. Compact paired the responsibilities across two reviewers. Triaged put a screening pass ahead of Full. Even when a patch was too large to inline, reviewers could request its parts through the Model Context Protocol (MCP). All 11 leaves received every change under `src/`. The five Codex leaves received the whole patch. The six Gemini leaves read selectively, missing some changes under `tests/`. Delivery alone tells us little about comprehension.

Recall counts distinct causes delivered at P1. Precision counts finding rows, including duplicates. The pool favors problems these reviewers could find. It says nothing about defects all of them missed.

| Review | Runtime recall | Including tests | Runtime precision | MCP attempts | Elapsed seconds |
|---|---:|---:|---:|---:|---:|
| Full | 7/10 | 8/12 | 11/12 | 791 | 1,156.4165 |
| Compact | 3/10 | 3/12 | 5/5 | 348 | 907.8360 |
| Triaged | 5/10 | 6/12 | 9/10 | 1,058 | 1,563.0007 |
| Slicing Bridge, delivered | 4/10 | 4/12 | 5/5 | 1,106 | 1,156.7798 |

Compact's five runtime findings were all supported. They described only three causes. The serial triage prepass used **614.5012 seconds** and 164 calls, raised no findings and sent the work to all four specialists. One of them alone caught a directory-exchange race. We made triage optional in `08d08969`. It would be hard to justify charging every review that startup time.

Even Full's score hides churn. Against the earlier Full at `6e1b3bf5`, shortening instructions cut calls from 1,127 to 791. Both scored 7/10, but the new review gained two causes and lost two. Elapsed time **rose 13.35%**.

## We divided lines more evenly than responsibility

On 20 December we tried Slicing Bridge at `a78717f2`. Slicing can keep a patch within packet limits without deleting code from the change. We adjusted the partition to fit our time budget. The first packet held 37 files, including **all 30 production files**. The other held 22 tests. Its completed review duplicated a runtime finding from the first packet. It also surfaced a new reproducible test weakness, outside the fixed population.

Full and Triaged had 1,800-second caps, Compact 1,200. For slicing we aimed at Full's observed wall time. The two pairs ran in parallel with 825 seconds per reviewer, then a serial audit got 330 seconds. The table charges the slower slice plus the audit, excluding packet preparation. Both Codex correctness reviews returned. Both Gemini structure reviewers on native `pi` and the final Codex auditor timed out. **Only 2/5 returned**, despite zero MCP errors.

We preferred Full for this deadline. The release, Gemini client, review axes and deadlines changed together. Interrupted usage records cannot establish equal billing. We still owe this idea a test with genuinely separate production subsystems, balanced packets, faster reviewers and enough time to finish synthesis. Each configuration here ran once.

## When history creates false positives

Shrinking the change itself has different risks. In a separate refactor on 18 December we tried to simplify the code while preserving behavior for its callers. We removed a voting mechanism after it introduced a blocking device-to-host synchronization. Carrying `--prior-review` across that reset led reviewers back to failure conditions that required the deleted mechanism. Starting afresh brought attention back to surviving code. We lack matched adjudication for an exact false-positive count.

For an incremental repair we still want the original objection in view. After a redesign we [start a fresh review](../review/invoke-and-aggregate.md). On a new model, compare both treatments on the same refactored tree and independently classify stale objections and missed live defects. [Isolation](../design/coordination-and-parallelism.md) protects independence. The best amount of history to disclose remains an empirical question.

[Next · 4. Persistent Experimentation](04-persistent-experimentation.md)
