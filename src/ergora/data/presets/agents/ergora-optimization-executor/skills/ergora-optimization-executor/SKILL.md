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

## External cluster execution

For an authorized remote run, keep the local workspace clean. Before launch, pin the candidate to an immutable local Git commit or a complete base-plus-patch artifact. Save the commit ID or the base ID, patch and SHA-256 digest in `$ERGORA_ROUND_EVIDENCE_DIR`. Freeze the workload, configuration, comparator and measurement window. Bind the matched measurements, numerical parity results, independent telemetry and resource-release references to the candidate and original job or operation ID. Record terminal status through teardown.

In V1, exploratory external evidence is supplementary. Declare external qualification with `inputs.extra.review_stage: measured-adoption` and supply frozen evidence. Without trusted runner and quality readback and acceptance authority, report adoption as unavailable. A digest alone cannot satisfy these gates.

## Leave verifiable evidence for the reviewer

Run authoritative commands to completion into a log file outside the repository, capture exit status immediately (never mask failures via `|| true` or piped truncators like `cmd | head` that can abort via `SIGPIPE` even under `pipefail`), and write concise verbatim receipts (unit test outputs, parity checks, and benchmark summaries) into `$ERGORA_ROUND_EVIDENCE_DIR` (outside git). Cite exact `file:line` locations and raw evidence filenames. In `artifacts.response`, report the exact `git_head`, files changed or reverted, command(s) run, before/after metrics, parity/test results, falsified constraints, and captured evidence file names.

## Advisory frontline observations and next-round leads

Choose probes, profiling, debugging and implementation tactics freely within the workspace grant and budget. Check the plan against live behavior and explain any necessary adjustment. After verified facts in `artifacts.response`, you may add a brief, separately labeled **Advisory frontline observations / next-round leads** section with exploratory profile breakdowns, dead ends and concrete follow-up hypotheses. These observations inform the next planner only. They carry no verification or decision authority and cannot override independent review.
