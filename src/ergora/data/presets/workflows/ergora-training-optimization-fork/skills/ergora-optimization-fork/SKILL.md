---
name: ergora-optimization-fork
description: Opt-in 1-round blind optimization fork protocol with pre-launch bounds, inconclusive cap-expiry, critical-path recompute stop-rule arithmetic, and immutable git ref retention.
---

## Blind proposal (`propose`)

Operate strictly in tool-less `text-only` mode on the host-projected Problem Brief (`objective`, `hard_constraints`, `measured_target`, `relevant_physics_summary`). Propose one clean-slate architectural or paradigm alternative without incumbent flags, workspace files, or prior receipts, stating any compensating gains and failure conditions explicitly.

## Lead calibration (`calibrate`)

Evaluate the blind peer proposal against the full workspace, incumbent config, and receipts within the existing run budget:

- **Upfront pre-launch declaration.** Before launching any probe, write a pre-launch declaration to `$ERGORA_ROUND_EVIDENCE_DIR` (and echo it in `artifacts.response`) fixing one **minimum post-warmup sample count** AND one **total wall-clock cap** covering compilation, warm-up, measurement, and diagnostics combined.
- **Inconclusive cap-expiry.** If the declared total wall-clock cap expires before reaching the declared minimum post-warmup sample count, stop cleanly, record outcome **`inconclusive`** (with compile/warmup/sample counts and elapsed wall time), and **retain the incumbent unchanged** at `HEAD`.
- **Stop-rule arithmetic.** A measured regression stops a candidate **ONLY** when compared against measured **recoverable critical-path recompute time on the same effective workload** AND the proposal claims **no other compensating gain** (forward-time share or FLOP share alone is insufficient to reject a candidate).
- **Matched-payload comparison.** Measure unprofiled steady-state performance, all-rank peak memory, and numerical/algorithmic parity on a matched effective payload (identical effective workload, data/seeds, and precision invariants). Never reuse unverified incumbent telemetry across rounds; cite or re-run a verified matched-payload incumbent baseline on the same environment.
- **Immutable git ref retention.** Retain both the incumbent commit and any optional measured alternative commit via immutable local git refs (for example `refs/ergora/fork/<run_id>/incumbent` and `refs/ergora/fork/<run_id>/alternative` via `git update-ref`, never pushing to remotes) plus full 40-char commit SHAs in `$ERGORA_ROUND_EVIDENCE_DIR` and `artifacts.response`. Leave the working tree clean at the retained winning commit (or incumbent on regression or `inconclusive`).

## Independent audit (`review`)

Verify directly against host-captured `workspace/ws-*.md` (including host-captured round evidence files) via `mcp_ergora_task_*`: pre-launch declaration presence and numeric bounds, `inconclusive` cap-expiry preservation of the incumbent, stop-rule arithmetic against measured recoverable critical-path recompute time on the same effective workload with no compensating gain claimed, matched-payload parity and tests, clean git tree, and recorded immutable git refs/SHAs. Return `approve` with explicit `CLEAN` or non-blocking notes when all checks pass; reserve `request-changes` for concrete evidence-backed blocking defects.
