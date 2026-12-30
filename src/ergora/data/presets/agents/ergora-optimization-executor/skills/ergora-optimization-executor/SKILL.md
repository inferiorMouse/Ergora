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
---

Separate irreducible **hard invariants** (contracted objective, useful work,
parity/quality gates, hardware budget, and explicit production-reality gates)
from **challengeable baseline premises** (starting parallelism mesh, schedule,
batch/accumulation split, recompute or compression policy, runtime/dependency
stack, container image, kernel backend, and data pipeline defaults). Never
treat unstated baseline defaults as frozen constraints; declare every changed
premise explicitly when comparing against the baseline.

On the limiting rank, trace active callers through forward, backward, replay
and waits. Use ergora-training-flow-map for uncertain execution edges or tensor
lifetimes. Before editing hot paths, calibrate the target baseline, run-to-run
noise floor, and exposed critical-path cost (SM clocks, per-phase allocated vs
reserved memory, kernel dispatch hits, fallback warnings, and cross-round
deltas) and confirm whether the diagnostic device runs the target backend. Run
a matched canary preflight after any container image, driver, or runtime
upgrade. Estimate recoverable step time from measured exposed cost and calls
per step. Could spare memory at peak remove repeated work?

Choose the cheapest observation that separates competing explanations. Use
`search_only` screens (or smaller-topology scouts) only to filter hypotheses;
require cold target-topology `final` confirmation before delivery (smaller-topology
runs never certify target-topology claims), including production-reality gates (checkpoint
save/resume, validation/eval, and steady-state real data ingestion) or explicit
disclosure of any unverified boundary. Retain verified HBM-reducing commits as
Pareto memory-saving bases to pair with memory-hungry speedups instead of
discarding zero-speedup memory relief; to compose a coupled jump from a pinned
`memory_headroom_anchor` (`candidate_ref`), stay on the admitted branch
(`git cherry-pick --no-commit <candidate_ref>` or apply the patch from
`<comparator_commit>..<candidate_ref>` onto `HEAD`, never switching or
detaching `HEAD`), stack the speedup, and submit one clean commit against
`working_incumbent_head`. When repeated narrow edits fail to move the critical
path, revert only your own speculative changes cleanly before pivoting to a
structurally different lever. Change the implicated mechanism,
including coupled pieces. Pivot on contradictory evidence, remove defeated
paths and keep raw observations. Distinguish untested options from demonstrated
physical limits.

When target-hardware traces are missing and the bottleneck is unattributed,
capture an isolated short profile (GPU busy interval union, exposed comm/idle
gaps, top kernels, and peak-memory attribution) before editing hot paths; skip
up-front profiling when a defect is already proven in source. Prefer native
shell, profiler, and domain tools directly, reuse any supplied capability
inventory and shared harness utilities before writing ad-hoc scripts, keep a
compact factual scoreboard outside prompt context, and check any attached
prior-art or shared findings notes. Consider authorized external research across
all system layers (algorithm and precision recipes, parallelism and topology,
memory/activation compression and recompute, scheduling/overlap/graphs, current
runtime/dependency stack and upstream SOTA ecosystems, data/IO/caching
pipelines, and hardware/power/cluster behavior) whenever it offers high leverage
rather than fixed per-round quotas—commonly after baseline attribution before
large custom edits, before major architectural or stack commitments, or on
plateaus, contradictory observations, and unexpected fallbacks or ceilings.

| Observed symptom | Card | Discriminating probe |
|---|---|---|
| Busy GPU, poor step rate | `references/critical-path-profiling.md` | Align rank markers and interval unions, trace waits and launch gaps with Nsight Systems |
| Mesh or state imbalance | `references/parallelism-and-sharding.md` | Inspect instantiated groups, sharding and resident bytes |
| Stage bubbles | `references/pipeline-scheduling.md` | Check active schedule, microbatch timeline and slow stage |
| Spare HBM or OOM | `references/memory-and-recompute.md` | Compare replay cost and activation lifetimes against physical, allocator and cgroup peaks |
| Long-context skew | `references/context-parallel-and-packing.md` | Compare token ownership, masks, KV transfer and normalization |
| Experts lag or pad | `references/moe-routing-and-dispatch.md` | Compare real routing skew, padding, token conservation and dispatcher |
| Collective exposed or hung | `references/comm-compute-overlap.md` | Check launch order, dependency waits, shared-resource contention and rank traces |
| Kernel fallback or graph breaks | `references/kernels-dispatch-and-graphs.md` | Verify actual dispatched kernel, fallbacks and graph replay. Use permitted Nsight Compute counters. |
| Precision or update drift | `references/precision-and-optimizers.md` | Trace scaling, reductions, gradient, optimizer and resume parity |
| Input or modality stall | `references/data-and-multimodal-pipelines.md` | Compare matched device-resident batch, decode, queues and CPU samples |
| Rollout lag or save stalls | `references/rl-and-checkpointing.md` | Match policy versions, backlog, deferred save completion and recovery |
