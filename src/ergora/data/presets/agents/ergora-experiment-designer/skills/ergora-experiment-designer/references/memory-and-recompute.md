# Memory Lifetimes, Recompute, Allocator & Offload

*Reference clues only — reconcile logical tensors, allocator pools, and physical device peaks on the failing rank and phase.*

## 4-Way OOM Disambiguation

1. **`reserved >> active`, `active_awaiting_free ≈ 0`, + OOM with split blocks**: Actionable fragmentation (reusable cached blocks alone show `reserved >> active` without OOM—require allocation-failure + block-layout evidence). Where supported (PyTorch), test expandable segments (`PYTORCH_ALLOC_CONF` / `PYTORCH_CUDA_ALLOC_CONF`) after checking NCCL/graph compatibility.
2. **High `active_awaiting_free` in snapshot**: Multi-stream deferred frees (`record_stream()` + CPU run-ahead), **not** fragmentation. Replace with explicit `Event`/`wait_event()` ownership or bound CPU run-ahead.
3. **External peak (`nvidia-smi`) `>>` framework `reserved`**: Non-allocator GPU memory (NCCL buffers, cuBLAS/cuDNN workspaces, IPC contexts; note framework CUDA Graph private pools may count inside `reserved`). Separate allocator pools from external allocations before tuning allocators.
4. **SIGKILL / `oom-kill` with GPU headroom**: Host/cgroup RAM or pinned exhaustion. Audit cgroup `memory.current`, anon + pinned bytes, and workers; never sum per-process RSS (fork-shared double count) or poll `/proc/*/smaps_rollup` during timed steps (`mmap_lock` stalls).

## Recompute, Snapshot & Offload Traps

- **Recompute physics**: Recompute high-byte, low-FLOP ops (norms, pointwise, softmax); save heavy GEMMs and **never recompute collectives** (`whole_moe` replays routing and dispatch/combine traffic). Recomputing FlashAttention saves near-zero memory. Under `torch.compile`, sweep `activation_memory_budget` before coarse layer checkpoints.
- **Snapshot blind spots**: Ring-buffer truncation yields unmatched frees and invalid baselines; CUDA Graph pools look quieter in traces while retaining equal or higher peak VRAM.
- **Expandable segments hazards**: Virtual-memory stitching can conflict with CUDA Graph + NCCL auto-registration or bypass pluggable allocators—validate exact replay stability.
- **Offload & NUMA**: Avoid synchronous `save_on_cpu()` in hot loops; use pre-allocated pinned pools + async copy streams. Bind CPU threads and memory to each GPU's local PCIe NUMA node *before* pool init (remote NUMA cuts bandwidth ~3× and breaks overlap). Verify reload finishes before first consumer and check CPU AdamW contention.
