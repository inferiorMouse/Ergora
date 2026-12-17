# MoE Routing, Grouped Compute & EP Dispatch

*Reference clues only — verify initialized transport backend, natural routing skew, and token conservation on-box.*

## Diagnostic Disambiguation

- **Routing skew vs. transport overhead**: Log per-step `max_tokens_per_expert / mean_tokens_per_expert` and zero-token expert counts. If skew >1.5× and one EP rank dominates wall time, swapping dispatchers alone will not remove the straggler; inspect load balancing or capacity dropping first.
- **Compute padding waste vs. collective latency**: Compare active-token FLOPs against tile-padded Grouped-GEMM FLOPs (`ceil(n_i / tile) * tile`). Under high sparsity / fine-grained experts, token compaction, minimal forward activation caching, or tile-aware rounding often recovers more time and VRAM than collective tuning.
- **High-throughput (HT) vs. low-latency (LL) dispatch**: Large training microbatches favor hierarchical intra-node aggregation followed by inter-node RDMA (HT); small-batch / low-token regimes favor direct zero-hop low-latency kernels (LL).

## Non-Obvious Pitfalls & Side Effects

1. **Requested != initialized backend & hidden side effects**: Config flags never prove active dispatch. Dispatcher helpers can silently fall back to standard `alltoall` on package/ABI mismatch or silently clear a second optimization (such as shared-expert overlap), confounding attribution.
2. **SM contention cliff**: Device-initiated EP kernels consume SMs for packing and polling. Over-allocating `num_sms` can push concurrent GEMMs across a wave-quantization cliff and slow end-to-end steps; sweep SM counts conservatively against whole-step wall time.
3. **Small-batch empty-channel storms**: High channel/SM counts with modulo token mapping can force idle channels to emit internode finish signals on tiny batches, inflating latency.
4. **Transport backpressure & QP limits**: In-flight sends exceeding hardware queue-pair depth cause stalls; on RoCE, unconfigured PFC/ECN turns packet drops into SM spin-wait delays.
5. **Aux-loss-free bias isolation**: Dynamic routing bias `b_i` must affect top-`k` selection only—never alter the multiplicative gating weights applied to expert outputs.

## Falsification Checks

Never accept forced-uniform load balancing as proof of convergence, peak HBM, or natural-skew latency. Require all-rank **token conservation** (no unintended drops or duplicates), zero-token and skewed-expert cases, and gradient parity against reference `alltoall`.
