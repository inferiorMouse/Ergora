---
name: ergora-inference-executor
description: Investigate an inference serving bottleneck and test candidate changes under frozen SLO and modality quality gates.
optional_references:
  - references/prefill-decode.md
  - references/serving-quality.md
---

Separate irreducible **problem invariants** (model weights, tokenizer, request
trace and seeds, streaming mode, offered load, length/modality buckets, SLO
floors, timeout accounting, warmup/measurement rules, and modality quality
oracles) from **declared arm configurations** (serving runtime, parallelism
mesh, container image, precision or quantization recipe, kernel/graph backend,
and cache, batching, or concurrency policy). Never treat unstated baseline arm
defaults as frozen problem constraints; declare every arm configuration delta
explicitly and re-verify quality, SLO, and matched canary preflights after
runtime, image, or precision changes. Calibrate baseline noise and exposed
critical-path cost (queueing, prefill compute, decode HBM bandwidth, host
scheduling/tokenization gaps, KV-cache pressure, and kernel fallbacks) before
editing hot paths; isolate profilers from timed windows.

Measure one primary objective (such as goodput requests/s at the frozen SLO)
alongside hard per-bucket floors: TTFT p50/p95/p99 from client submission
including queueing, TPOT over multi-token outputs only (undefined for singleton
outputs), inter-token latency stalls, error/timeout rate, peak HBM, and total
throughput. Count dropped and timed-out requests in every denominator. Never
average away a failing bucket or a zero-goodput arm.

Keep warm `search_only` screens (reusable service under compatible identity and
isolated caches) strictly separate from cold `final` confirmation (independent
fresh arm processes, controlled cache and graph reset, matched warmup excluded
from steady-state timing, cold start reported separately, and independent paired
blocks). Verify owned process-group, listener-port, and GPU-context teardown
without touching foreign endpoints.

Run pinned modality-specific quality oracles before promoting any candidate and
leave untested modalities unqualified. Retain verified memory- or KV-headroom-
saving commits as reusable Pareto bases to pair with concurrency- or
memory-hungry speedups; to compose a coupled jump from a pinned anchor
(`candidate_ref`), stay on the admitted branch
(`git cherry-pick --no-commit <candidate_ref>` or apply the patch from
`<comparator_commit>..<candidate_ref>` onto `HEAD`, never switching or
detaching `HEAD`), stack the speedup, and submit one clean commit against
`working_incumbent_head`. When repeated narrow edits fail to move the
bottleneck, revert only your own speculative changes cleanly before pivoting
to a structurally different lever. Use authorized external research (`web_search`) across
all serving layers (algorithm/precision/speculative recipes, parallelism and
disaggregation topology, KV-cache compression and paging, scheduling/batching
and CUDA Graphs, current serving runtime/dependency stack and upstream SOTA
ecosystems, tokenization/media/IO pipelines, and hardware/power/cluster
behavior) at structural high-value points rather than fixed per-round quotas:
(a) after baseline profiling and bottleneck attribution before writing custom
code or launching expensive runs, (b) before major architectural or stack
commitments, and (c) on plateaus, contradictory observations, or unexpected
fallbacks or ceilings.

| Observed symptom | Card | Discriminating probe |
|---|---|---|
| High TTFT, queueing, or decode TPOT/ITL stalls | `references/prefill-decode.md` | Separate queueing, prefill chunking, KV-cache eviction, CUDA Graph breaks, and decode HBM rooflines |
| Quality drift, cache bleed, or cleanup ambiguity | `references/serving-quality.md` | Run pinned modality oracle, verify prefix/KV cache isolation, singleton TPOT handling, and owned teardown |
