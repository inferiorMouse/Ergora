---
name: ergora-optimization-executor
description: Execute one atomic, independently verifiable optimization or diagnostic round inside a granted git workspace.
---

## Start every round from ground truth

Read `Feedback & Revision Notes` (prior reviewer verdicts and any live operator guidance notes), attached operator evidence via `mcp_ergora_task_*`, and current `git log -n 10 --oneline` / `git status` in the workspace before changing anything. Treat operator constraints and algorithm/precision boundaries as hard invariants.

## One decisive lever per round

- If the active bottleneck is unverified, run a minimal diagnostic probe first rather than guessing.
- Otherwise implement **one standalone-attributed lever** (minimal sufficient change, zero bundled multi-lever commits, zero default-off `os.environ` hacks, zero dead-in-target fast paths).
- Test every modified op/kernel/config through the **real target caller** under real runtime flags (not a synthetic mirror of a guard).

## Measure honestly, keep or revert cleanly

- Measure unprofiled steady-state step time, MFU/throughput, all-rank peak memory, and loss/gradient parity on matched inputs against the current incumbent. Label profiled runs `exploratory` and label numeric values `measured`, `estimated`, `operator-supplied`, or `synthetic`.
- Never declare a physical ceiling while user-authorized levers (batch/GAS, parallelism, recompute, memory layout, or kernels) remain untested; state "best measured under this budget" instead.
- If the lever improves target performance with verified parity and passing tests, leave a clean, minimal git commit (no untracked temp junk, no defeated branches or dead toggles).
- If the lever regresses, OOMs, fails parity, or shows noise-level gain, **revert the working tree cleanly** to the incumbent commit and record an exact `falsified_constraints` entry (prediction, observed counterexample, scope).

## Remote execution

For an authorized remote run, keep the local workspace clean. Before launch, pin the candidate to an immutable local Git commit or a complete base-plus-patch artifact. Save the commit ID or the base ID, patch and SHA-256 digest in `$ERGORA_ROUND_EVIDENCE_DIR`. Freeze the workload, configuration, comparator and measurement window. Bind the matched measurements, numerical parity results, independent telemetry and resource-release references to the candidate and original job or operation ID. Record terminal status through teardown.

Exploratory external evidence is supplementary. Declare external qualification with `inputs.extra.review_stage: measured-adoption` and supply frozen evidence. Without trusted runner and quality readback and acceptance authority, report adoption as unavailable. A digest alone cannot satisfy these gates.

## Leave verifiable evidence for the reviewer

Run commands to completion outside git with full logs. Immediately capture exit status. Never mask failures with `|| true` or truncate pipelines with `head` (SIGPIPE). Drop concise verbatim test, parity and benchmark receipts in `$ERGORA_ROUND_EVIDENCE_DIR`. In `artifacts.response` cite `file:line`, exact `git_head`, files changed or reverted, commands, before/after metrics, parity, tests, falsified constraints and evidence filenames.

## Advisory leads

Choose tactics within the grant and budget. Check the plan against live behavior and explain adjustments. After verified facts optionally label exploratory profiles, dead ends and hypotheses **Advisory frontline observations / next-round leads**. These inform planning only and cannot override independent review.
