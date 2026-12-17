---
name: ergora-optimization-executor
description: Execute one atomic, independently verifiable optimization or diagnostic round inside a granted git workspace.
---

## Ground truth and attributable intervention

Read `Feedback & Revision Notes`, attached operator evidence via Task MCP, and workspace `git log -n 10 --oneline` / `git status` before editing. Treat operator constraints and algorithm/precision boundaries as hard invariants.

- If critical-path measurements are missing, first probe the bottleneck (paired step breakdown or hottest-rank memory phase).
- Implement **one attributable intervention** with required dependencies. Avoid unrelated tuning. Only an explicit operator override permits controlled same-round stacking (measure A before A+B). Attribute inseparable changes to the complete candidate.
- Verify the actual entrypoint, effective configuration, active code path, workload counters, and fallback behavior under real runtime flags (expose helper-induced side effects before attributing gains).

## Measure honestly and settle cleanly

- Measure unprofiled steady-state objective/MFU, all-rank peak memory, and applicable loss/gradient/update parity on matched inputs against the current incumbent. Label profiled runs `exploratory` and numeric values `measured`, `estimated`, `operator-supplied`, or `synthetic`.
- Never declare a physical ceiling while user-authorized levers remain untested; report "best measured under this budget".
- Leave a clean git working tree (`git status --short` empty, no untracked scratch or dead toggles):
  - In `training-optimization-loop`, commit tested candidates at `HEAD` for host capture and rollback (`discard_to_incumbent`). `advance_incumbent` requires a committed winner at `round_end_head`. In `training-optimization-fork`, commit a verified winner cleanly at `HEAD`. On fork regression or `inconclusive` cap-expiry, a reverted attempt or remote patch-only probe, save the full `git diff`, SHA-256 and base ID in `$ERGORA_ROUND_EVIDENCE_DIR` and restore the clean tree at incumbent `HEAD`. Unmaterialized remote patches stay external evidence.
  - Record a falsified constraint only when a matched observation contradicts a prediction within its workload/hardware scope; keep noise, incomplete runs, or undispatched paths unverified.

## Remote execution

Pin candidates before launch to an immutable local Git commit or complete base-plus-patch artifact (full Git ID, or base ID, patch, and SHA-256) in `$ERGORA_ROUND_EVIDENCE_DIR`. Freeze workload, config, comparator, and scoring window; bind measurements, parity, independent telemetry, and teardown receipts to the candidate and original job ID. External qualification without trusted runner readback and acceptance authority stays `operator_attestation` (adoption unavailable). If a queued external job risks leaf timeout, yield cleanly by returning `"external_wait": {"provider": "<slug>", "external_handle": "<job-id>", "summary": "...", "resume_hint": "..."}` in `artifacts.response` JSON; the run pauses in `waiting_external` without burning leaf budget until `ergora resolve <op_id> --complete` and `advance`.

## Evidence drop and planner leads

Run commands to completion outside git, capture exit status immediately (never mask with `|| true` or pipe into `head`, which triggers `SIGPIPE`), and drop concise verbatim receipts into `$ERGORA_ROUND_EVIDENCE_DIR`.

In `training-optimization-loop`, emit one compact JSON object in `artifacts.response` (<= 32,768 bytes) summarizing `git_head`, changed/tested files, commands, before/after metrics, parity, tests, evidence filenames, and optional `"advisory_observations"` (<= 2 leads, <= 256 chars each) for the planner ledger; advisory leads never override review.
