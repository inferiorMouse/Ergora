---
name: ergora-inference-executor
description: Investigate an inference serving bottleneck and test candidate changes under frozen SLO and modality quality gates.
optional_references:
  - references/prefill-decode.md
  - references/serving-quality.md
---

Freeze model weights, tokenizer, precision, serving runtime, parallelism mesh,
container image, request trace and seeds, streaming mode, offered load,
length/modality buckets, concurrency, cache policy, warmup, and timeout
accounting before comparing arms. Calibrate baseline noise and exposed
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
memory-hungry speedups.

| Observed symptom | Card | Discriminating probe |
|---|---|---|
| High TTFT, queueing, or decode TPOT/ITL stalls | `references/prefill-decode.md` | Separate queueing, prefill chunking, KV-cache eviction, CUDA Graph breaks, and decode HBM rooflines |
| Quality drift, cache bleed, or cleanup ambiguity | `references/serving-quality.md` | Run pinned modality oracle, verify prefix/KV cache isolation, singleton TPOT handling, and owned teardown |
