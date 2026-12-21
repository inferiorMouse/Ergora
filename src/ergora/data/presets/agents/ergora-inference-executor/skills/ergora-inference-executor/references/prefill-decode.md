# Prefill, Decode, Batching & KV-Cache Roofline

*Reference clues only — verify against live serving source and unprofiled on-box measurements.*

## Separate Prefill, Queueing, and Decode Bottlenecks

- **TTFT includes client queueing**: Measure TTFT from client submission to first emitted token. Separate server admission/queue delay from prefill kernel time before tuning attention or GEMMs.
- **Prefill-decode interference**: Long prompts preempting decode iterations create ITL spikes and tail TPOT regressions. Inspect chunked-prefill token budgets, scheduler iteration priorities, and max-num-batched-tokens limits.
- **Decode is HBM-bandwidth and launch-latency bound**: At low batch sizes, weight reads and KV-cache fetches dominate; small Python scheduler overhead or CUDA Graph breaks show up as inter-kernel gaps. Verify active CUDA Graph capture buckets and fallback eager paths.
- **KV-cache paging and prefix isolation**: Track KV block utilization, preemption/recompute counts, and swap stalls. Flush or isolate prefix caches between timed blocks so warm cache hits never masquerade as algorithmic speedups.

## Serving Runtime & Concurrency Traps

- **Throughput vs SLO cliff**: Goodput collapses nonlinearly past saturation. Sweep offered load across short/long length buckets below and near saturation; a faster mean with a broken p99 TTFT or ITL bucket fails the SLO gate.
- **Speculative decoding and quantization**: Measure end-to-end accepted tokens/s and tail latency under real workloads; draft-model overhead or low acceptance on shifted domains can worsen p99 even when best-case decode looks faster.
- **Cold start vs steady state**: Report engine startup, weight load, JIT/compile, and CUDA Graph capture times separately from the post-warmup steady-state window; never bury compilation inside warmup without disclosing cold-start impact.
