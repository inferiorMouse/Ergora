# 4. Persistent Experimentation

English · [简体中文](../zh-CN/chronicles/04-persistent-experimentation.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*When the Planner Had No Hands — and a Faster Run That Failed Review*

One candidate finished its training job and lost its way back to the reviewer because a summary was too long. Another never got past the planner. The most interesting failure made it all the way through measurement with a good score.

## Four chances to improve the same run

On 18 December 2026 we crossed two workflows with two Codex executor settings, `high` and `persistent`. Each workflow ended in blind review. One added a read-only planner before execution. The planner and reviewer used Gemini `xhigh` via native `pi`. Our bet was that a fresh specialist could spend time choosing a promising direction and save the executor a wasted trial.

The vision-language-action training workload ran on four nodes of eight H200 GPUs each. Two baseline runs gave **9.2506% mean model FLOPs utilization (MFU)**, measured on the slowest rank. We fixed the training recipe. Relative loss error had to stay within 1% on average and 20% on any step, peak physical memory within 135 GiB and outer wall-time drift within 3%. Each arm started with 5,400 seconds and at most one GPU submission.

| Workflow and effort | Ergora | Raw MFU | What reached the operator |
|---|---|---:|---|
| Execute → review, persistent | `abc910b3` | 11.50% | Independently advanced, +2.25 percentage points |
| Execute → review, high | `3b488328` | 11.30% | Rejected, no gain credited |
| Plan → execute → review, high | `cfbaccd2` | 10.74% | Recovered offline, no review |
| Plan → execute → review, persistent | `cfbaccd2` | — | No GPU submission |

The separate planning step cost **16–17 minutes**. In the persistent arm the planner made 130 reads and returned 22.5 KB of malformed JSON. The executor never ran. In the high arm the executor did submit a job. Its external handoff exceeded the former 300-character summary limit. Offline recovery took another 14 minutes 11 seconds and established a gain of 1.49 percentage points. It could not supply the missing independent decision.

The planner could read source but had no shell or profiler to try the idea. A client that enforces valid JSON could still leave the planner guessing which path actually ran. And the failed handoff was our own interface defect. We widened the field in `91a7f978`.

## Follow the work into warmup

The two-leaf high run passed the raw quality check. Increased prefetching had moved roughly **75% of one decoding workload into a 530.7-second warmup**. Steps 6–25 regressed by 4.59–6.52 seconds. The blind reviewer followed the work across the timing boundary and rejected the apparent improvement. The observation establishes what moved. It tells us nothing about intent.

The persistent executor removed actual input-prompt preparation and dilated-convolution overhead. The measurement took 133.43 seconds, with 1.17% outer drift, 106.46 GiB peak memory and mean/maximum relative loss errors of 0.049%/0.738%. The reviewer advanced that candidate. The run took 43 minutes 17 seconds plus **an extension of 21 minutes 8 seconds**. It used no extra GPU submission.

So **2/2 versus 0/2** counts workflows reaching both GPU execution and independent review. Only **1/2 versus 0/2** advanced an incumbent. Each cell had one observation, across three releases, with unequal time. We cannot rank reasoning settings from that.

We retired the bundled planner in `cbdf07d2` and kept [independent milestone review](../design/coordination-and-parallelism.md). With faster clients, repeat on one release with equal time. Compare an optional proposal with mandatory planning, separately measuring malformed responses, time to first probe and accepted gains. Try fresh reviewers from the same and different model families on the warmup case. Family diversity may help. Independent authority is required either way.

[Next · 5. Measuring Real Hardware](05-hardware-measurement.md)
