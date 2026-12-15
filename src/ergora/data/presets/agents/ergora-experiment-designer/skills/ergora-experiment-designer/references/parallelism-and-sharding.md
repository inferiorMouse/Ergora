# Parallelism Meshes & State Sharding

*Reference clues only — verify effective mesh layout, wrapper order, and communication against live source and on-box measurements.*

## Mesh Ordering & MoE Parallel Folding

- **Fastest fabric innermost**: Order mesh axes slowest-to-fastest outer-to-inner (`[pp, dp_replicate, dp_shard, cp, tp]`). Under sharded DP + CP, flatten `(dp_shard, cp)` into one parameter-sharding group so CP ranks share state sharding instead of replicating weights.
- **Independent MoE folding**: Fold Attention (`TP * CP`) and MoE (`ETP * EP`) independently on shared PP stages. Check both divisibility constraints: `W % (TP * PP * CP) == 0` AND `W % (ETP * EP * PP) == 0`; minimum world size is `PP * lcm(TP * CP, ETP * EP)` (not the product, and not `PP * max(...)` unless one divides the other). Active MoE parameters do not equal resident HBM parameters.

## Sharding & Composition Pitfalls

- **Strict wrapper order (FSDP2 / DTensor)**: Apply `PP -> TP -> activation checkpointing -> per-block compile -> FSDP2`. Reversing TP and FSDP mixes local tensors with distributed tensors; wrapping `torch.compile` outside sharding hooks induces graph breaks.
- **Silent FSDP2 traps**:
  - Gradient accumulation uses `set_requires_gradient_sync(is_last_microbatch)` (not legacy `no_sync()`).
  - `reshard_after_forward=True` can leave cached state resident in `no_grad()` frozen subtrees and adds redundant all-gathers in pure eval.
  - Explicit forward prefetch (`set_modules_to_forward_prefetch`) raises simultaneous unsharded weight residency and can deadlock on conditional/dynamic module order.
- **Inter-node sharding wall**: Equal-width full parameter+gradient+state sharding with reshard-after-forward adds an extra backward weight `all-gather` (`~3P` total collective volume vs. `~2P` for optimizer+grad sharding, `~1.5×`, varying with dtype and reshard policy). Once block all-gather time exceeds block compute over inter-node links, switch to hybrid sharding (shard intra-node, replicate inter-node).
- **Non-elementwise optimizers**: Matrix-level updates (e.g., orthogonalizing 2D parameter updates) cannot run independently on dim-0 slices without gathering full matrices or using tensor-atomic sharding.

## Falsification Check

Measure actual all-gather counts and simultaneous unsharded parameter peaks across forward, backward, and recompute—reduced nominal state bytes can still coexist with a higher execution peak.
