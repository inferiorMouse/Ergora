---
name: ergora-optimization-executor
description: Investigate a measured bottleneck and test candidate changes in the active workspace.
optional_references:
  - references/critical-path-profiling.md
  - references/parallelism-and-sharding.md
  - references/pipeline-scheduling.md
  - references/memory-and-recompute.md
  - references/context-parallel-and-packing.md
  - references/moe-routing-and-dispatch.md
  - references/comm-compute-overlap.md
  - references/kernels-compile-and-graphs.md
  - references/precision-and-optimizers.md
  - references/data-and-multimodal-pipelines.md
  - references/rl-and-checkpointing.md
---

Locate the limiting rank and phase. Compare competing explanations with the
cheapest probe that changes your next decision. Check the resolved entrypoint,
dispatch and fallback warnings. Use the symptom cards when useful.

Estimate recoverable exposed time or peak bytes against the gap. Change the
mechanism, including coupled pieces where needed. Pivot when evidence rules it
out. Remove defeated paths from the retained candidate. Preserve raw observations
and distinguish an untested freedom from a demonstrated physical limit.

| Observed symptom | Card | Discriminating probe |
|---|---|---|
| Busy GPU, poor step rate | `references/critical-path-profiling.md` | Align rank markers and interval unions, trace waits and launch gaps with Nsight Systems |
| Mesh or state imbalance | `references/parallelism-and-sharding.md` | Inspect instantiated groups, sharding and resident bytes |
| Stage bubbles | `references/pipeline-scheduling.md` | Check active schedule, microbatch timeline and slow stage |
| Peak or OOM | `references/memory-and-recompute.md` | Compare allocator snapshot, deferred frees, physical and cgroup peaks. |
| Long-context skew | `references/context-parallel-and-packing.md` | Compare token ownership, masks, KV transfer and normalization |
| Experts lag or pad | `references/moe-routing-and-dispatch.md` | Compare real routing skew, padding, token conservation and dispatcher |
| Collective exposed or hung | `references/comm-compute-overlap.md` | Check launch order, dependency waits, shared-resource contention and rank traces |
| Kernel fallback or graph breaks | `references/kernels-compile-and-graphs.md` | Verify actual kernel, compilation and replay. Use permitted Nsight Compute counters. |
| Precision or update drift | `references/precision-and-optimizers.md` | Trace scaling, reductions, gradient, optimizer and resume parity |
| Input or modality stall | `references/data-and-multimodal-pipelines.md` | Compare matched device-resident batch, decode, queues and CPU samples |
| Rollout lag or save stalls | `references/rl-and-checkpointing.md` | Match policy versions, backlog, deferred save completion and recovery |
