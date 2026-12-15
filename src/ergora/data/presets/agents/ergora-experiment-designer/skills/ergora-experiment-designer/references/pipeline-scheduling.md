# Pipeline Scheduling & Stage Balancing

*Reference clues only — verify actual schedule activation, backward splits, and stage timelines on-box.*

## Schedule Selection by Dominant Bottleneck

- **Early-stage activation peak bound**: Standard 1F1B retains up to `p` in-flight microbatches of activations on stage 0; symmetric V-shape memory-bounded schedules cut peak per-stage activation units substantially (e.g., V-Half to ~`1/2` and V-Min to ~`1/3` of 1F1B peak depending on schedule/chunks) without coarse layer recompute. Watch sensitivity to stage-time variance.
- **Warmup/cooldown bubble bound with tight weight memory**: Prefer ZB-V (1× weights, balanced activations across ranks, near-zero bubble) or Interleaved 1F1B (verify the `v×` P2P volume increase does not regress slower inter-node fabrics without P2P overlap).
- **Cross-node MoE All-to-All exposed inside PP**: Prefer DualPipeV (cut-in-half V-shape with 1× cluster weights on `p/2` ranks) or 1F1B batch-level EP overlap with delayed `wgrad`; reject mirrored DualPipe whenever 2× weight/optimizer residency breaches HBM headroom.

## Non-Obvious Pipeline Traps

1. **Two hidden gates for ZeroBubble**: Near-zero bubble fails unless (a) backward actually splits `dgrad` and `wgrad` inside fused linear kernels (rather than executing them atomically), AND (b) global grad-norm clipping / Inf-NaN checks use optimistic post-update rollback instead of an end-of-step synchronous `AllReduce` barrier across stages.
2. **Boundary-stage OOM & straggler bubble**: Uniform layer splits overload stage 0 (token embeddings) and stage `p-1` (LM head, vocab logits, multi-token prediction heads), creating boundary OOMs and stalling every microbatch. Assign asymmetric stage layouts and pair with chunked/fused cross-entropy.

## 3-Way Timeline Disambiguation

- **Idle wedges only at warmup/cooldown**: Schedule bubble — increase microbatches or switch schedule.
- **Every steady cycle shows `p-1` stages stalled on P2P `recv` from one stage**: Stage compute imbalance — rebalance layers asymmetrically or isolate MoE/modality skew on the slow stage.
- **Steady gaps inside every stage aligned with `send`/`recv` or EP collectives**: Exposed communication — enable P2P/EP overlap, reduce interleaving chunks `v`, or shift to DualPipeV / EP-overlap 1F1B.
