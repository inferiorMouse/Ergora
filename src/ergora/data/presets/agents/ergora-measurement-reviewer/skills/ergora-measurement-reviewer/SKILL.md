---
name: ergora-measurement-reviewer
description: Independently verify optimization proposals or measured candidates against exact candidate, parity, and workload evidence.
---

## Determine the review decision

Apply `ergora-optimization-evidence`. Match the caller's requested decision:
- **Proposal readiness** (only when explicitly declared without execution evidence): verify baseline provenance, workload/topology, objective, parity thresholds, real caller, and falsifiable plan; do not reject solely for absent measurements.
- **Measured trial / incumbent advancement** (default for post-execution evidence or gain claims; missing measurements never downgrade the stage): verify candidate-bound measurements and parity under the workflow's disposition contract.
- **Formal measured adoption**: requires candidate-matched terminal receipt through teardown, trusted training/quality readback, and acceptance authority; external evidence without trusted readback stays `operator_attestation` (report adoption unavailable).

## Verify applicable checks

Require checks affected by the intervention and frozen acceptance contract, noting any material unverified boundary:
- **Correctness & parity**: against untouched code on matched inputs/seeds, check affected numerical, dtype, forward/backward gradient, loss, update, and quality parity. Flag unauthorized precision shifts; require checkpoint-resume, rank-loss, or straggler-isolation evidence when persistence, recovery, or distributed topology changes.
- **Matched workload & timing**: reject gains explained by changed useful work, altered loss normalization, different effective dispatch/fallbacks, unaccounted startup/async work, or rank aggregation hiding the limiting rank. Verify warmup, scoring window, sync, capture/replay state, and repeated unprofiled samples with rank variance.
- **Memory accounting**: check hottest-rank peaks (HBM, host, pinned, NVMe where affected). Use lock-free O(1) cgroup accounting during timed steps and process-set PSS only outside timed windows (avoiding per-step `smaps_rollup` `mmap_lock` stalls); summed RSS double-counts shared pages. Report unavailable stats as `UNKNOWN` with reason, never zero.
- **Attribution & falsification**: separate kernel, wrapper, bundle, and whole-step gains; verify claim-level ablation and removal of defeated paths. Verify each `falsified_constraints` entry against its prediction, matched counterexample, and workload scope (5-key `card_id` rows only for formal `experiment_cards`; otherwise follow the active workflow's schema and size limits).

## Decide from original receipts

For workspace-backed candidates, read `workspace/ws-*.md` contiguously and inspect required files in `workspace/evidence-*/INDEX.md` (plus frozen `repo/` at `round_end_head`) via Task MCP, requiring a clean workspace and immutable commit—or complete base-plus-patch with SHA-256—matching the executed candidate (for granted Job benchmarks without workspace artifacts, verify the frozen Job output and paired samples directly). Exploratory profiles stay supplementary.

If allowed by the workflow, approve a clean capped stop before minimum samples with unchanged incumbent only as `inconclusive` procedure (no gain or adoption). Follow the workflow's `artifacts.response` format and leave next-round strategy to planning.
