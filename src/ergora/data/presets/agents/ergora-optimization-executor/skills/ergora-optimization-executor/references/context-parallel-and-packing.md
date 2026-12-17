# Context Parallelism & Variable-Length Packing

*Reference clues only — verify remote token dependencies, loss weighting, and cross-rank balance on live inputs.*

## Selecting a Context-Parallel Mechanism

- **Ulysses (All-to-All)**: Lowest intra-node latency with zero causal ring imbalance, but hard-capped at `d_ulysses <= H_kv` under GQA (exceeding replicates KV heads). Overlap A2A with QKV/output projections where supported.
- **All-Gather KV CP**: Often beats Ring CP under GQA (`H_kv << H_q`) with complex packed document masks (`cu_seqlens` / `BlockMask`), because `O(S * H_kv)` KV transfer is dwarfed by `O(S^2 * H_q)` attention compute.
- **2D Hybrid CP (Ulysses + Ring)**: Place Ulysses A2A intra-node (`<= min(GPUs/node, H_kv)`) and Ring P2P inter-node to scale past head caps.
- **Dynamic CP**: For heavy-tailed variable-length SFT/RL, assign per-microbatch power-of-2 CP sizes via length-aware bin packing so short sequences stay at `CP=1` instead of paying cross-rank sync overhead.

## Silent Correctness & Straggler Traps

1. **Deceptively fast local-only CP**: Misconfigured CP group sizes or masks can silently drop remote-partition attention and boost throughput while corrupting math. **Falsifier**: construct an input whose exact output and gradient depend on a token in another CP partition and compare against a `CP=1` reference.
2. **Zig-Zag collapse on varlen / sparse masks**: Static Zig-Zag (`2 * CP` chunks) only balances one dense causal triangle; packed multi-document masks (`cu_seqlens`) or sparse masks break symmetry and reintroduce >2× rank imbalance.
3. **Balance by `sum(L_i^2)`, not `sum(L_i)`**: Equal token counts across DP ranks still create severe attention stragglers (one 64K document costs 16× the attention FLOPs of sixteen 4K documents). Balance packed batches across DP by quadratic attention work.
4. **Silent packing math bugs**:
   - EOS tokens do **not** isolate attention across packed samples—verify document masks (`cu_seqlens`) AND per-document RoPE `position_ids` resets.
   - Preserve the declared loss numerator, denominator, and weighting across ranks (for token-averaged objectives, normalize by global valid tokens rather than averaging microbatch means; never silently rewrite sequence/group-weighted objectives into token weighting).
   - Mask padding before MoE routing or auxiliary load-balance loss, and report throughput in valid loss-bearing tokens/s rather than padded slot capacity.
