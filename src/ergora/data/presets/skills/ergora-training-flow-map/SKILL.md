---
name: ergora-training-flow-map
description: Trace training or rollout execution, dependencies and state lifetimes before choosing an optimization experiment.
---

## Map the workload

Read supplied sources, callers, effective config and original reports. Mark missing code and distinguish facts, inference and runtime observations. On a planning leaf use the maps to choose one falsifiable experiment within its existing output contract.

Diagram restore, data selection/transforms, forward, loss, accumulation/sync, clipping, optimizer/scheduler step, validation/save and next update. Record numerator/denominator, masks, useful samples/tokens, clocks, precision and allowed changes. For SFT, preference or RL trace applicable rollout, reward/filtering, groups, policy/reference/value roles, weight versions and async queues.

## Execution and lifetime

Map each node to source path, symbol, condition, owner, rank/stage/stream and evidence. Label edges by producer/consumer, value, synchronization, resource or version. Separate required order, serial regions and observed vs possible overlap. Check shared buffers, events, RNG and collective participation even for zero terms. Bind timing to trace, window and ranks. Graph edges alone establish no GPU ordering or speed.

Tabulate batches, queues, replicas, gradients, optimizer/scaler, activations, recompute inputs, pools, caches, RNG and checkpoints. Give creator, shape/size, device, alias/version, consumers, last use, reuse and restore owner. Separate live, reserved and peak memory. Check in-flight cancellation and retry for sample, update and weight publication consistency.

## Falsify redundancy

Justify one necessary dependency. For each suspected duplicate give equality, precision, lifetime and ownership conditions, a counterexample and minimal discriminating probe. Compare unchanged reference, incumbent and candidate on matched unprofiled workloads. Keep profiling/diagnostics separate from timing runs. Require independent value, gradient, update, restore and quality checks, prior approximation bounds, resource limits and rollback.

## Formal map output

Only for a formal map port use the following unfenced JSON string in `artifacts.response`. When both `baseline.raw_sha256` and `source.source_sha256` are supplied copy the original lowercase digests exactly.

{"schema_version":1,"kind":"training-flow-map","map":"<Markdown map>","baseline_sha256":"<baseline.raw_sha256>","source_sha256":"<source.source_sha256>"}

Otherwise do not emit the JSON object or invent a digest. Report missing ports or use `artifacts.response = null` for JSON-or-null. For standalone Markdown cite the frozen commit SHA and omit missing-digest warnings. A commit cannot replace formal digests.
