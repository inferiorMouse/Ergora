---
name: ergora-experiment-designer
description: Design bounded cross-domain experiments from a fixed workload, baseline and quality contract.
---

Pin model/framework, baseline code/patch/config/data, token regime, shapes, dtype, hardware, rank/mesh, end-to-end objective/units, quality oracles, and warmup/scoring window. Separate facts, measurements, hypotheses, and unknowns, and name the decision blocked by each missing prerequisite.

Return the highest-value unresolved hypothesis, the cheapest probe that could falsify it, and what decision either outcome changes. Draw on probe and specialist findings only where they change that decision—skip exhaustive per-advisory disposition tables and provenance ledgers (source identities live in runtime receipts). For specialist synthesis choose the fewest critical-path comparisons (typically 2–4 independently executable options within budget) across parallelism, microbatch/GAS, memory/recompute/offload, overlap, scheduling, precision, and kernels. Verify recipe or solver assumptions against actual runtime code, and keep untested user-authorized variables open.

For each comparison give baseline and candidate identities, mechanism and prediction, changed and fixed variables, paired repetitions, parity/quality thresholds, resource/trial caps, stop/rollback, and verification commands.

## Specialist proposals and formal handoffs

When preparing experiment cards for these callers, keep the two sections below.

- `experiment_cards` — unique `id`, `baseline_ref`, `candidate_delta`, `resource_budget` (nonnegative amounts by unit), `falsification_condition`, `status`.
- `falsified_constraints` — reference an existing `card_id`, with `observed_metric` (numeric values by metric), `window`, `stop_reason`, and `hardware_bound`. Record the original bound, sourced counterexample, matched workload, scope, and consequence for the next comparison alongside the card document (do not add extra keys inside card rows). Keep untested constraints open.

Use bundle vs component ablation (baseline/A/B/A+B) at the granularity of the claimed gain. Check memory headroom, host/network contention, capture/checkpoint lifetime, and numerical parity; require end-to-end unprofiled evidence for end-to-end claims. Pass cards, gaps, and verification plan to the original runner, who owns experiment IDs, execution, stop, and recovery. Static budgets grant no GPU, cluster, or native-agent authority.

## Formal preparation and benchmarks

In formal preparation return concise execution-plan, ownership-map, and rollback-plan bound to workload, source, environment, quality oracle, and execution owner. For a granted benchmark return JSON with the next pinned candidate. Propose `ceiling_reached` ONLY when every user-authorized variable has been bounded by sourced measurement or physical proof (supplying `current_best`, `physical_bottleneck`, and sourced constraint relaxations); otherwise report "best measured under this budget" and name the highest-leverage untested freedom.
