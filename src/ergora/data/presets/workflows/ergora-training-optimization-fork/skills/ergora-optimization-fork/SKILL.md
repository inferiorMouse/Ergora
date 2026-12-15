---
name: ergora-optimization-fork
description: Bounded calibration and independent procedural audit for a blind paradigm proposal.
---

## Lead calibration (`calibrate`)

Evaluate the blind proposal against the live workspace, incumbent, and receipts within budget:

- **Pre-launch declaration.** Before launching any probe, write a declaration to `$ERGORA_ROUND_EVIDENCE_DIR` fixing one **minimum post-warmup sample count** AND one **total wall-clock cap** covering compile, warmup, measurement, and diagnostics.
- **Inconclusive cap-expiry.** If the cap expires before reaching minimum samples, stop cleanly, record **`inconclusive`** (compile/warmup/sample counts, elapsed wall time) in `$ERGORA_ROUND_EVIDENCE_DIR`, and keep the incumbent unchanged at `HEAD`.
- **Stop-rule arithmetic.** Stop early on regression when measured regression cost exceeds recoverable critical-path cost on the same effective workload plus credible compensating gains (in time/step with overlap and uncertainty—never forward time or FLOP share alone), or when remaining budget cannot complete a decisive probe.
- **Matched-payload comparison.** Measure unprofiled steady-state performance, all-rank peak memory, and parity on matched effective workload, data/seeds, and precision invariants against a verified same-environment incumbent baseline.
- **Candidate provenance.** Save full Git object IDs (40/64 hex) for incumbent and alternative in `$ERGORA_ROUND_EVIDENCE_DIR`. Commit a verified winner cleanly; on regression or `inconclusive`, restore the clean tree at incumbent `HEAD` (this workflow has no host trial rollback) and always drop the tested alternative's complete `git diff` patch, its SHA-256, and base commit ID into `$ERGORA_ROUND_EVIDENCE_DIR` (an optional create-once local ref `refs/ergora/fork/<run_id>/r<round>-<role>` plus resolved commit ID may supplement—never replace—the patch). Never push.

## Independent audit (`review`)

Inspect `workspace/ws-*.md`, `workspace/evidence-*/INDEX.md`, and `repo/` via Task MCP (never rely on stripped `calibrate` prose). Verify pre-launch bounds, `inconclusive` incumbent preservation or stop-rule arithmetic, matched-payload parity/tests, clean git tree (`git_status_short` empty), and captured candidate provenance (committed winner at `round_end_head` or base commit + complete patch + SHA-256). Return `approve` (explicit `CLEAN` when empty) or `request-changes` citing exact blocking gaps.
