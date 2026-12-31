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
  - references/kernels-dispatch-and-graphs.md
  - references/precision-and-optimizers.md
  - references/data-and-multimodal-pipelines.md
  - references/rl-and-checkpointing.md
  - references/pareto-and-research.md
  - references/training-flow-map.md
---

Separate **hard invariants** (objective, useful work, parity/quality gates, hardware budget, production-reality gates) from **challengeable baseline premises** (parallelism, schedule, batch/accum, recompute/compression, runtime/image, kernels, data defaults). Declare every changed premise explicitly.

On the limiting rank, trace active callers (use `references/training-flow-map.md` for uncertain edges or tensor lifetimes). Before editing hot paths, calibrate baseline, noise floor, and exposed critical-path cost, confirm the diagnostic device runs the target backend, and run a matched canary preflight after any image, driver, or runtime upgrade. Capture an isolated short profile when traces are missing and the bottleneck is unattributed (skip if proven in source); check whether spare peak HBM removes repeated work.

Use `search_only` screens or smaller-topology scouts only to filter hypotheses; require cold target-topology `final` confirmation (smaller topologies never certify target-topology claims), including production-reality gates (checkpoint save/resume, eval, real data) or explicit unverified-boundary disclosure. Retain verified HBM-reducing commits as Pareto anchors; when composing a pinned `memory_headroom_anchor`, stay on the admitted branch (never switch or detach `HEAD`) and submit one clean commit against `working_incumbent_head` (commands, calibration, 7-layer research: `references/pareto-and-research.md`). Revert only your speculative edits cleanly before pivoting when narrow edits miss the critical path; drop defeated paths, keep raw observations, and separate untested options from physical limits. Prefer native tools, shared harnesses, and an out-of-prompt scoreboard.

| Symptom | Card | Probe |
|---|---|---|
| Busy GPU, slow step | `references/critical-path-profiling.md` | Rank markers, interval unions, waits, launch gaps (Nsight Systems) |
| Mesh/state skew | `references/parallelism-and-sharding.md` | Groups, sharding, resident bytes |
| Stage bubbles | `references/pipeline-scheduling.md` | Schedule, microbatch timeline, slow stage |
| Spare HBM or OOM | `references/memory-and-recompute.md` | Replay cost and activation lifetimes vs physical/allocator/cgroup peaks |
| Long-context skew | `references/context-parallel-and-packing.md` | Token ownership, masks, KV transfer, normalization |
| Experts lag/pad | `references/moe-routing-and-dispatch.md` | Routing skew, padding, token conservation, dispatcher |
| Comm exposed/hung | `references/comm-compute-overlap.md` | Launch order, waits, contention, rank traces |
| Fallback/graph break | `references/kernels-dispatch-and-graphs.md` | Dispatched kernel, fallbacks, graph replay (Nsight Compute if permitted) |
| Precision/drift | `references/precision-and-optimizers.md` | Scaling, reductions, grad/optimizer/resume parity |
| Input/modality stall | `references/data-and-multimodal-pipelines.md` | Device-resident batch, decode, queues, CPU samples |
| Rollout/save stall | `references/rl-and-checkpointing.md` | Policy versions, backlog, deferred save completion, recovery |
