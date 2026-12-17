# Low-Precision Training, Optimizers & Numerical Parity

*Reference clues only — honor the task's fixed precision redlines; never alter precision unless explicitly authorized.*

## End-to-End Numerical Path & Format Traps

Trace the full path: **weights -> forward -> backward dgrad/wgrad -> collectives -> accumulation -> optimizer state & update -> resume**. Faster GEMMs that shift cost into casting, transposes, or communication yield zero net gain.

- **Delayed vs. current FP8**: Delayed scaling reads once (stale `amax` spikes risk NaN/overflow; verify `reduce_amax` across TP/CP so ranks do not diverge). Current scaling avoids lag at 2× bandwidth (can regress skinny GEMMs).
- **Blockwise FP8 & accumulation truncation**: Blockwise scaling (`1x128` act / `128x128` weight) localizes outliers, but narrow Tensor-Core accumulation (e.g., Hopper FP8 WGMMA ~14-bit mantissa) drifts on large-`K` GEMMs unless partial sums promote periodically to FP32 registers.
- **Microscaling (MXFP8 / NVFP4)**: Confirm hardware-native vs. emulated dispatch. In NVFP4 training recipes (e.g., Blackwell microscaled FP4), verify recipe stabilizers: 2D weight block scaling (`W`/`W^T`), outlier transforms (Hadamard), stochastic rounding, and high-precision sensitive layers (embeddings, norms, attention, head, tail blocks). Training FP4 weights are not a deployable PTQ checkpoint.
- **FP8 collectives**: Sharded FP8 weight `all-gather` halves weight-AG bytes (not total DP traffic when grad `reduce-scatter` stays BF16/FP32); keep grad reduction FP32 unless parity is proven.

## Optimizer & Parity Traps

1. **BF16 "stuck weight" trap**: Updating BF16 master/model weights with round-to-nearest at small LRs (cooldown, SFT, RL) drops updates `< 0.5 ULP` silently. **Falsifier**: log non-zero weight-delta fraction per step; use FP32 masters or stochastic rounding.
2. **Matrix-aware optimizers (e.g., Muon)**: Orthogonalization needs full 2D gradient matrices (incompatible with naive dim-0 sharding without gather/scatter), aspect-ratio scaling, and well-conditioned polar steps to avoid BF16 drift.
3. **Retire weak parity oracles**: Never trust `exit 0` from helper scripts (parse numeric metrics directly). Single-step `cosine >= 0.99` misses backward/wgrad bugs, drift, and RL collapse—require matched-seed forward + backward/grad parity, multi-step loss/grad-norm trajectories, and post-checkpoint next-update parity (weights + optimizer + RNG + amax).
