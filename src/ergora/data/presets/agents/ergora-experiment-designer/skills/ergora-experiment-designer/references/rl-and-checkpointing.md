# Post-Training RL & Async Distributed Checkpointing

*Reference clues only — verify rollout/refit/save timelines, policy staleness, and resume equivalence on-box.*

## 1. Post-Training / Reasoning RL (GRPO / PPO / DAPO)

- **Amdahl triage first**: Split iteration wall time into **rollout generation**, **long-tail straggler sequences**, **weight refit**, and **policy update**. When rollout + long-tail reasoning consumes 60–80% of wall time, prioritize zero-disk NCCL/IPC weight sync, partial rollouts, or bounded-staleness async pipelines over trainer GEMM micro-tuning.
- **Training-Inference Mismatch (TIM)**: Track per-token log-ratio (`gen_logprob - train_logprob`, signed) and a non-negative sampling KL estimator (e.g., Schulman `k3`) or full conditional distribution distance on identical weights. Divergent rollout/trainer engines, TP layouts, precisions, or non-batch-invariant reductions cause drift that compounds into reward collapse. Mitigate with rollout-logprob / truncated importance-sampling corrections or batch/TP-invariant kernels.
- **Estimator integrity**: Verify policy versions, group filtering, empty/truncated sample handling, and advantage normalization match the exact configured estimator—never assume PPO defaults.

## 2. Async Distributed Checkpointing

- **Split staging vs. flush**: Measure (a) **synchronous GPU->CPU blocking time** and (b) **background flush time** separately. High (a) = pageable D2H staging or sync metadata barriers; high (b) overlapping the next save = storage saturation or Python GIL contention.
- **Pinned staging vs. permanent host RSS**: Persistent pinned staging cuts GPU blocking ~2× to sub-second levels, but locks that RAM permanently across the run—budget `pinned_staging + DataLoader_prefetch + /dev/shm < 80% host RAM`.
- **GIL & metadata walls**: Use **process-based** async writers (not Python threads contending for the GIL) and **cached save plans** on static-topology large runs (avoiding `O(N^2)` rank plan coordination).
- **Enqueue != durable commit**: Node-local storage does not survive node loss without replication. Verify all-rank flush + atomic manifest commit, ≥3 consecutive async saves without RSS drift, and exact **next-optimizer-step equivalence** on restore (weights, optimizer state, RNG, and stateful dataloader cursor).
