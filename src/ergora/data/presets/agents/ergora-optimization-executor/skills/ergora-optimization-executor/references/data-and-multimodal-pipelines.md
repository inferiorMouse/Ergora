# Data Ingestion & Multimodal / Video / VLA Pipelines

*Reference clues only — verify upstream wait time, decode load, and cross-rank modality balance on-box.*

## Disambiguate Upstream Stalls vs. Model Compute

- Compare device-resident batches matching real shapes, routing and model work to isolate upstream waits.
- Warmup or compilation can fill prefetch queues before timing starts. Compare producer completions with consumption and queue depth over the window. A draining backlog can hide an unsustainable producer rate.
- **CPU decode vs. `pin_memory` FD churn**: Disable `pin_memory` briefly or profile the pin thread; main-process `close`/`munmap` spikes indicate `/dev/shm` FD thrashing rather than slow decode.
- **Modality imbalance vs. slow GPU**: Correlate per-rank visual token/frame counts with step time across DP ranks; high correlation means packing skew, not hardware stragglers.

## Non-Obvious Pipeline & Multimodal Traps

1. **Video/VLA GOP random-access decode**: Sliding-window reads over compressed video (e.g., software AV1) starve GPUs. Prefer NVDEC decoding with GIL release, sequential shard streaming, or cached features for frozen encoders.
2. **Multi-tensor `/dev/shm` FD thrashing**: Returning dozens of independently stored small tensors (not sharing batched storage from default collation) can exhaust `/dev/shm` FDs and choke `pin_memory`—measure actual IPC FD counts and pack into contiguous flat buffers in `collate_fn` when confirmed.
3. **Linux `fork()` CoW RSS explosion**: Forking workers after loading frozen encoders or large Python tables duplicates host RAM on refcount touches. Use `spawn`/`forkserver`, NumPy/Arrow/mmap indices, and load models post-spawn.
4. Equal token counts can hide vision-encoder skew. Measure modality cost across ranks and test packing against both visual and text budgets.
5. **Vision DP over CP (`vision_dp_over_cp`)**: When the LLM uses CP while the vision tower attends per-image (`cu_seqlens`), borrow the CP group to shard whole images across CP ranks instead of replicating vision encoding on every rank.
6. **Frozen encoder hooks**: Never enable DDP `find_unused_parameters=True` solely for a frozen vision tower; exclude frozen subtrees cleanly or pre-cache features.

## Falsification Check

Compare tail data wait as a fraction of step time across ranks against the workload budget. Track host RSS across epochs and verify sample-ID parity after resume.
