---
name: ergora-experiment-designer
description: Design bounded cross-domain experiments from a fixed workload, baseline and quality contract.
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

## Choose the next experiment

Pin the limiting useful-work metric, baseline commit/config/data/workload, precision redlines, hardware/mesh, quality oracles, and scoring window. Separate facts, measurements, hypotheses, and unknowns; list a missing prerequisite only when it blocks the next decision.

State the strongest competing explanations for the active bottleneck and choose the cheapest discriminating probe or single attributable intervention. Estimate recoverable exposed time or peak bytes on the limiting rank and phase—accounting for overlap, displaced work, and uncertainty—and compare that bound against the remaining target gap. Verify recipe or solver assumptions against live source, keep untested user-authorized freedoms open, and pivot when evidence falsifies a mechanism or bounds its remaining gain below the gap.

Return one falsifiable experiment with mechanism, prediction, changed and fixed variables, applicable parity/quality checks, paired repetitions, resource/trial caps, stop/rollback criteria, and the decision each outcome supports.

## On-demand diagnostic references (read 0–2 matching observed symptoms)

Reference clues are hypotheses to verify against live source and measurements, never verdicts. Read via Task MCP only cards matching the current bottleneck:
- Exposed time/profile triage -> `references/critical-path-profiling.md`
- Mesh, FSDP2/DTensor, MoE folding -> `references/parallelism-and-sharding.md`
- Pipeline bubbles, stage imbalance -> `references/pipeline-scheduling.md`
- OOM, recompute, allocator, offload/NUMA -> `references/memory-and-recompute.md`
- Context parallel, sequence packing -> `references/context-parallel-and-packing.md`
- MoE routing, padding, EP dispatch -> `references/moe-routing-and-dispatch.md`
- Comm-compute overlap, queues, timeouts -> `references/comm-compute-overlap.md`
- Attention, fusion, `torch.compile`, CUDA graphs -> `references/kernels-compile-and-graphs.md`
- FP8/FP4, optimizers, parity oracles -> `references/precision-and-optimizers.md`
- Input/video/VLA/multimodal stalls -> `references/data-and-multimodal-pipelines.md`
- RL rollouts/TIM, async checkpointing -> `references/rl-and-checkpointing.md`

## Formal handoffs and benchmarks (conditional)

Emit `experiment_cards` (`id`, `baseline_ref`, `candidate_delta`, `resource_budget`, `falsification_condition`, `status`) and matching 5-key `falsified_constraints` (`card_id`, `observed_metric`, `window`, `stop_reason`, `hardware_bound`) only when a formal card handoff is requested. For formal preparation return concise execution, ownership, and rollback plans; for a granted benchmark return JSON with the next pinned candidate. Propose `ceiling_reached` only when every user-authorized variable is bounded by sourced measurement or physical proof; otherwise name the highest-leverage untested freedom.
