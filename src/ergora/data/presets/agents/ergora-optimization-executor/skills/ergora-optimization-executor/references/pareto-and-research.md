# Pareto Anchor Composition, Calibration, and External Research

## Baseline calibration and profiling

Before editing hot paths, calibrate the target baseline, run-to-run noise floor, and exposed critical-path cost (SM clocks, per-phase allocated vs reserved memory, kernel dispatch hits, fallback warnings, and cross-round deltas), and confirm the diagnostic device runs the target backend. Estimate recoverable step time from measured exposed cost and calls per step, and check whether spare peak memory can remove repeated work.

When target-hardware traces are missing and the bottleneck is unattributed, capture an isolated short profile covering GPU busy interval union, exposed comm/idle gaps, top kernels, and peak-memory attribution before editing hot paths (skip up-front profiling when a defect is already proven in source). Prefer native shell, profiler, and domain tools directly, reuse supplied capability inventories and shared harness utilities before writing ad-hoc scripts, keep a compact factual scoreboard outside prompt context, and check any attached prior-art or shared findings notes.

## Composing a coupled jump from a memory-headroom anchor

Retain verified HBM-reducing commits as Pareto memory-saving bases to pair with memory-hungry speedups instead of discarding zero-speedup memory relief.

To compose a coupled jump from a pinned `memory_headroom_anchor` (`candidate_ref`):

1. Stay on the admitted branch (never switch or detach `HEAD`).
2. Bring the anchor changes into the working tree via `git cherry-pick --no-commit <candidate_ref>` or by applying the patch from `<comparator_commit>..<candidate_ref>` onto `HEAD`.
3. Stack the paired speedup change on top of the memory headroom.
4. Submit one clean commit against `working_incumbent_head`.

## Authorized external research taxonomy

Use authorized external research whenever it offers high leverage rather than on fixed per-round quotas—commonly after baseline attribution before large custom edits, before major architectural or stack commitments, or on plateaus, contradictory observations, and unexpected fallbacks or ceilings.

Consider all seven system layers:

1. Algorithm and precision recipes
2. Parallelism and topology
3. Memory/activation compression and recompute
4. Scheduling, overlap, and CUDA graphs
5. Current runtime/dependency stack and upstream SOTA ecosystems
6. Data, IO, and caching pipelines
7. Hardware, power, and cluster behavior
