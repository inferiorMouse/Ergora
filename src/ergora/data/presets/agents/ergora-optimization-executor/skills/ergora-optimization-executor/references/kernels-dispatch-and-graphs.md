# Kernels, Dispatch & CUDA Graphs

*Reference clues only — verify dispatched kernels, fallback paths, and graph replay counts in live traces.*

## Dispatch & Fusion Hierarchy

- **Dense vs. custom-mask attention**: Verify that dense causal/GQA and custom/document-mask attention dispatch to fused hardware-appropriate backends rather than unfused fallbacks, and that cached block/mask metadata matches actual document boundaries without per-step rebuilds.
- **Chunked linear cross-entropy**: On large vocabularies (`>= 64k`), chunked fused LM-head + cross-entropy avoids materializing `[B*T, V]` logits, often reclaiming 40–60% VRAM before paying recompute FLOPs.
- **Escalation ladder**: Verify active kernel dispatch and audit the current runtime/dependency stack against upstream SOTA ecosystems -> explicit kernel fusion, host-overhead removal, CUDA Graphs, or portable tiled DSLs -> architecture-specialized kernels only when roofline proves a remaining register, tensor-memory, or warp-specialization gap.

## Silent Dispatch & Graph Traps

1. **Silent fallback** can follow from strides, `head_dim`, mask/bias dtypes, or hooks. Compare dispatched kernel names in live traces. A different SM architecture can select another GEMM or convolution backend on a proxy GPU; parity there leaves the direction of the target speed change unverified.
2. **Capture != replay in CUDA Graphs**:
   - Verify steady steps actually *replay* cached graphs rather than repeatedly recapturing on shape or bucket misses, and copy outputs whose storage will be overwritten by the next replay.
   - Audit non-capturable syncs (host-device scalar reads, unpadded MoE token counts, dynamic scalers), RNG/dropout state progression, private graph-pool VRAM, and post-checkpoint steps.
3. **Incumbent compiler/JIT wrappers (legacy-repo trap only)**: If an incumbent codebase already enables a framework compiler or JIT wrapper, check traces for silent recompile-cap fallbacks or sharding-order graph breaks and compare bypassing or removing it against keeping it.
4. **Custom kernel numerics**: Upcast BF16/FP16 to FP32 for reductions and transcendentals (`exp`, `log`, `rsqrt`, softmax, RMSNorm); test backward parity on non-contiguous, odd-length, and aliased views.
