# Communication-Compute Overlap & Fabric Triage

*Reference clues only — verify concurrent intervals and end-to-end step time on-box.*

## Diagnostic Disambiguation

- **Queue serialization vs. dependency stall**: If async collectives on separate streams launch only *after* compute finishes, check hardware work-queue limits (`CUDA_DEVICE_MAX_CONNECTIONS=1` collapses CUDA streams; oversubscribed `GPU_MAX_HW_QUEUES` serializes ROCm).
- **CPU-lead deficit vs. link bound**: An empty GPU stream *ahead* of an async all-gather or EP dispatch signals late host launch, not NIC saturation.
- **True overlap vs. SM/HBM contention**: Measure interval-union wall time, never summed per-stream durations. Overlap regresses E2E steps whenever concurrent GEMM slowdown exceeds hidden comm time. Verify active collective protocols from runtime logs rather than inferring protocol solely from profiler kernel symbol names.

## Overlap & Fabric Traps

1. Compare queue settings under the actual driver and parallelism stack. A single connection can preserve launch order or serialize independent streams. Check both outcomes in the trace.
2. **Decouple overlap from delayed `wgrad`**: A/B plain comm overlap separately from delayed weight-gradient compute (watch helpers enabling both, and audit shared-expert overlap, recompute, and CUDA Graph conflicts).
3. **FSDP2 cross-stream fragmentation**: Separate AG streams on dynamic MoE/varlen shapes can fragment the allocator (`reserved >> active`); test keeping `reshard_after_forward=True` on all blocks except the final block.
4. **Zero-copy / direct-P2P alternatives**: When intra-node collectives stay exposed or contend for SMs/CUs, prefer symmetric-memory copy-engine overlap or fused comm-compute kernels.
5. **3-way timeout triage (Flight Recorder first)**: Inspect `scheduled`/`started`/`completed` dumps before raising timeouts:
   - Divergent `seq_id`/shapes across ranks -> **app/compiler desync** (most timeouts).
   - Uniform `seq_id`, few ranks lagging -> **straggler** (clocks, ECC, data, or one rail).
   - All `started`, none `completed` on one PG -> first verify collective op/count/order agreement and device kernel progress across ranks; only after ruling those out treat as a **fabric/QP fault hypothesis** and test that rail with collective microbenchmarks.
6. Check rank ownership against the actual launcher and GPU-to-NIC topology. Nested launchers can multiply the intended worker count. Compare the resolved world size and bindings with the allocation.
