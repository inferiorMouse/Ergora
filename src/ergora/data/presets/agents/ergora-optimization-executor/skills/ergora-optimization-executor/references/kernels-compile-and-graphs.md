# Kernels, Attention Dispatch, Compilers & CUDA Graphs

*Reference clues only — verify dispatched kernels, recompile counts, and replay counts in live traces.*

## Attention & Fusion Hierarchy

- **Dense vs. custom-mask attention**: Use fused FlashAttention (or vendor ASM/CK equivalent) for dense causal/GQA. Use block-sparse compiled attention (e.g., PyTorch FlexAttention) for custom/document masks **only** when `BlockMask` caching matches mask semantics (broadcast only invariant dims—never reuse across differing document boundaries; per-shape `create_block_mask` triggers recompiles).
- **Chunked linear cross-entropy**: On large vocabularies (`>= 64k`), chunked fused LM-head + cross-entropy avoids `[B*T, V]` logits, often reclaiming 40–60% VRAM before paying recompute FLOPs.
- **Escalation ladder**: Regional `torch.compile` -> portable tiled DSLs (Triton / TileLang) -> architecture-specialized kernels only when roofline proves a remaining register, tensor-memory, or warp-specialization gap.

## Silent Dispatch, Compiler & Graph Traps

1. **Silent fallback** can follow from strides, `head_dim`, mask/bias dtypes or hooks. Compare kernel names in traces. A different SM architecture can select another GEMM or convolution backend on a proxy GPU. Parity there leaves the direction of the target speed change unverified.
2. **Regional compile over `fullgraph=True`**: Compile repeated compute blocks rather than whole-trainer `fullgraph=True` to avoid distributed/RL graph breaks and multi-minute compile latency.
3. **Silent recompile-limit fallback**: Compilers silently fall back to eager after hitting recompile caps (frequent when toggling `requires_grad` in RL or varying multimodal shapes). Run smoke checks with `TORCH_LOGS="graph_breaks,recompiles,cudagraphs,+dynamic"` and `torch.compiler.set_stance("fail_on_recompile")`.
4. **Capture != replay & CUDAGraph Trees**:
   - Call `torch.compiler.cudagraph_mark_step_begin()` per step and `.clone()` graph outputs surviving past the next replay (prevents silent overwrite and pool OOMs).
   - Dynamic shapes do not remove capture cost—verify steady steps actually *replay* rather than recording new tree branches.
   - Audit non-capturable syncs (`.item()`, unpadded MoE token counts, dynamic scalers), RNG/dropout progression, private graph-pool VRAM, and post-checkpoint steps.
5. **Custom kernel numerics**: Upcast BF16/FP16 to FP32 for reductions and transcendentals (`exp`, `log`, `rsqrt`, softmax, RMSNorm); test backward parity on non-contiguous, odd-length, and aliased views.
