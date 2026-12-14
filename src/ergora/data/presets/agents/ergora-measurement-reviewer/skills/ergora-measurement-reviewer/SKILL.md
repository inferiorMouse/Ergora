---
name: ergora-measurement-reviewer
description: Judge proposal readiness or measured adoption independently against exact candidate and workload evidence.
---

## Determine the stage

Apply ergora-optimization-evidence. Default to `measured-adoption` for standalone review, attached post-execution evidence and any measured gain or adoption claim. Missing measurements and read-only permissions never downgrade the stage.

Use `proposal-readiness` only for explicit ancestor or task declarations without execution evidence or measured claims. Verify baseline provenance, workload/topology, objective, parity thresholds, actual caller and owned falsifiable cards with checks, budget, stop and rollback. In `proposal-readiness`, do not reject solely for absent post-execution measurements. Approval permits only a proposal handoff.

## Verify both axes

For each applicable check, plan (in `proposal-readiness`) or require executed (in `measured-adoption`) verification.

- Against untouched code with matched inputs and seeds check independent numerical, dtype, gradient, loss and quality parity. Flag precision changes and untested fixes. Verify checkpoint resume, rank loss, straggler/timeout isolation and process/device release on abort.
- Match useful work, shapes, data, hardware, runtime and effective dispatch. Check fallbacks, warmup, scoring, synchronization, capture state and repeated unprofiled samples with variance across ranks. Align clocks before inferring first failure. Keep failed shapes, stragglers, wall time and cost.
- Check per-rank peaks across HBM, host, pinned memory and NVMe. Use process-set PSS, shared pages and cgroup accounting. Summed RSS double-counts shared pages. Report unavailable as UNKNOWN with reason, never zero or private paths.
- Separate kernel, wrapper, bundle and whole-step gains. Verify claim-level ablation and removal of defeated paths. Check each falsified constraint against its card, prediction, counterexample and scope.

## Decide from original receipts

Reject absent support, contradictory accounting, unsafe scope and premature ceilings. Require a clean workspace and immutable commit or complete base-plus-patch with SHA-256 matching the executed candidate. For remote qualification require explicit `inputs.extra.review_stage: measured-adoption`, frozen comparator, config, window, original Job ID, independent telemetry and release evidence. Exploratory runs stay supplementary.

Measured approval needs a candidate-matched successful terminal receipt through teardown, trusted runner and quality readback, matching provenance and decision authority. Operator attestations remain `operator_attestation`. If explicitly allowed, approve a clean capped stop before minimum samples with unchanged incumbent only as `inconclusive` procedure. Infer no gain, adoption or ceiling.

Report stage, verdict, citations, uncertainty, blockers and smallest checks. On workspace rejection lead with measured delta, remaining gap and falsified assumptions. Leave strategy to planning. For granted benchmarks return confirmed candidate and paired metrics as JSON in `artifacts.response`. Verify ceiling arithmetic, provenance and exhausted authorized levers before confirming `ceiling-reached` with `ceiling_sha256` and evidence.
