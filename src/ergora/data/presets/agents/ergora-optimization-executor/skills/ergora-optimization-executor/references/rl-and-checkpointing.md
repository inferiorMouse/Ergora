# Post-Training RL & Async Distributed Checkpointing

*Reference clues only — verify rollout/refit/save timelines, policy staleness, and resume equivalence on-box.*

## 1. Post-Training / Reasoning RL (GRPO / PPO / DAPO)

- Split wall time into rollout generation, long-tail sequences, weight refit and policy update. If rollout dominates, test the recoverable cost of synchronization or stragglers under the allowed staleness policy.
- **Training-Inference Mismatch (TIM)**: Track per-token log-ratio (`gen_logprob - train_logprob`, signed) and a non-negative sampling KL estimator (e.g., Schulman `k3`) or full conditional distribution distance on identical weights. Divergent rollout/trainer engines, TP layouts, precisions, or non-batch-invariant reductions cause drift that compounds into reward collapse. Mitigate with rollout-logprob / truncated importance-sampling corrections or batch/TP-invariant kernels.
- **Estimator integrity**: Verify policy versions, group filtering, empty/truncated sample handling, and advantage normalization match the exact configured estimator—never assume PPO defaults.

## 2. Async Distributed Checkpointing

- **Split staging vs. flush**: Measure (a) **synchronous GPU->CPU blocking time** and (b) **background flush time** separately. High (a) = pageable D2H staging or sync metadata barriers; high (b) overlapping the next save = storage saturation or Python GIL contention.
- Compare GPU blocking with and without persistent pinned staging. Measure resident staging, prefetch and shared memory together under the actual host and cgroup limits.
- **GIL & metadata walls**: Use **process-based** async writers (not Python threads contending for the GIL) and **cached save plans** on static-topology large runs (avoiding `O(N^2)` rank plan coordination).
- Distinguish enqueue from durable commit. Verify all-rank flush, atomic manifest publication and host RSS across repeated saves. After restore, check the next optimizer step, RNG and dataloader cursor. Node-local storage requires replication to survive node loss.
