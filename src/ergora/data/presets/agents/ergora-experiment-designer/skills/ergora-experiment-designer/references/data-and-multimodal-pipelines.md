# Data Ingestion & Multimodal / Video / VLA Pipelines

*Reference clues only — verify upstream wait time, decode load, and cross-rank modality balance on-box.*

## Disambiguate Upstream Stalls vs. Model Compute

- **Synthetic dummy-batch probe**: Run 10 steps on pre-allocated device tensors **matching real shapes, routing, and model work** (no constant tensors skewing MoE routing/lengths). If step time collapses, the bottleneck is upstream.
- **CPU decode vs. `pin_memory` FD churn**: Disable `pin_memory` briefly or profile the pin thread; main-process `close`/`munmap` spikes indicate `/dev/shm` FD thrashing rather than slow decode.
- **Modality imbalance vs. slow GPU**: Correlate per-rank visual token/frame counts with step time across DP ranks; high correlation means packing skew, not hardware stragglers.

## Non-Obvious Pipeline & Multimodal Traps

1. **Video/VLA GOP random-access decode**: Sliding-window reads over compressed video (e.g., software AV1) starve GPUs. Prefer NVDEC decoding with GIL release, sequential shard streaming, or cached features for frozen encoders.
2. **Multi-tensor `/dev/shm` FD thrashing**: Returning dozens of independently stored small tensors (not sharing batched storage from default collation) can exhaust `/dev/shm` FDs and choke `pin_memory`—measure actual IPC FD counts and pack into contiguous flat buffers in `collate_fn` when confirmed.
3. **Linux `fork()` CoW RSS explosion**: Forking workers after loading frozen encoders or large Python tables duplicates host RAM on refcount touches. Use `spawn`/`forkserver`, NumPy/Arrow/mmap indices, and load models post-spawn.
4. **Equal tokens != equal vision FLOPs**: Packing purely by total sequence length leaves 5–10× vision-encoder compute skew across DP ranks when image/text ratios vary—use multi-constraint packing balancing both visual and text budgets.
5. **Vision DP over CP (`vision_dp_over_cp`)**: When the LLM uses CP while the vision tower attends per-image (`cu_seqlens`), borrow the CP group to shard whole images across CP ranks instead of replicating vision encoding on every rank.
6. **Frozen encoder hooks**: Never enable DDP `find_unused_parameters=True` solely for a frozen vision tower; exclude frozen subtrees cleanly or pre-cache features.

## Falsification Check

Confirm `data_wait_time < 2%` of step time across all DP ranks (p99, not rank-0 mean) over sustained multi-epoch runs with flat host RSS and exact sample-ID resume parity.
