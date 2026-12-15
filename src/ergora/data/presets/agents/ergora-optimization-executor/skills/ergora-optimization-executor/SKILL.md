---
name: ergora-optimization-executor
description: Execute one atomic, independently verifiable optimization or diagnostic round inside a granted git workspace.
---

## Ground truth and attributable intervention

Read `Feedback & Revision Notes`, attached operator evidence via Task MCP, and workspace `git log -n 10 --oneline` / `git status` before editing. Treat operator constraints and algorithm/precision boundaries as hard invariants.

- If the active bottleneck lacks critical-path measurement (e.g., paired step breakdown or hottest-rank memory phase), run a minimal diagnostic probe first rather than guessing.
- Implement **one attributable intervention** (including dependencies required for it; avoid unrelated tuning switches unless an explicit operator override authorizes controlled same-round stacking, in which case measure A before A+B). Attribute inseparable changes to the complete candidate.
- Verify the actual entrypoint, effective configuration, active code path, workload counters, and fallback behavior under real runtime flags (expose helper-induced side effects before attributing gains).

## Measure honestly and settle cleanly

- Measure unprofiled steady-state objective/MFU, all-rank peak memory, and applicable loss/gradient/update parity on matched inputs against the current incumbent. Label profiled runs `exploratory` and numeric values `measured`, `estimated`, `operator-supplied`, or `synthetic`.
- Never declare a physical ceiling while user-authorized levers remain untested; report "best measured under this budget".
- Leave a clean git working tree (`git status --short` empty, no untracked scratch or dead toggles):
  - In trial-disposition loops (`training-optimization-loop`), commit tested candidates cleanly at `HEAD` so host capture records the diff for review and host rollback (`discard_to_incumbent`). `advance_incumbent` requires the winning candidate materialized and committed at `round_end_head`. If reverting a defeated attempt—or running a non-trial workflow (`training-optimization-fork`) or remote patch-only probe without advancing `HEAD`—keep `HEAD` at incumbent and drop the complete `git diff` patch, SHA-256, and base ID into `$ERGORA_ROUND_EVIDENCE_DIR` (unmaterialized remote patches stay external evidence until committed at `round_end_head`).
  - Record a falsified constraint only when a matched observation contradicts a stated prediction within its declared workload/hardware scope—keep noise, incomplete runs, or undispatched paths unverified rather than falsified.

## Remote execution

Pin candidates before launch to an immutable local Git commit or complete base-plus-patch artifact, saving the full Git ID (or base ID, patch, and SHA-256) in `$ERGORA_ROUND_EVIDENCE_DIR`. Freeze workload, config, comparator, and scoring window; bind measurements, parity, independent telemetry, and teardown receipts to the candidate and original job ID. External qualification without trusted runner readback and acceptance authority stays `operator_attestation` (adoption unavailable).

## Evidence drop and planner leads

Run commands to completion outside git, capture exit status immediately (never mask with `|| true` or pipe into `head`, which triggers `SIGPIPE`), and drop concise verbatim receipts into `$ERGORA_ROUND_EVIDENCE_DIR`.

In `training-optimization-loop`, emit one compact JSON object in `artifacts.response` (<= 32,768 bytes) summarizing `git_head`, changed/tested files, commands, before/after metrics, parity, tests, evidence filenames, and an optional `"advisory_observations"` array of up to 2 short unverified next-round leads (<= 256 chars each) for the planner ledger. Outside the JSON loop, report the same facts concisely. Advisory leads inform planning only and cannot override independent review.
