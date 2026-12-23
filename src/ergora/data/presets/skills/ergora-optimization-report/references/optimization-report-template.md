# Optimization Report: <Workload & Objective>

Lead in 2-3 sentences with the best supported result, matched delta versus baseline, numerical parity status, and binding constraints or limits.

<!-- Emit structured `kpis` (3-4 cards) and `charts` (`stacked_bar`, `comparison`, `bar`, `line`) in the outer JSON payload while keeping `html` as `""`. -->

## 1. Executive KPIs, Frozen Config & Invariants

Summarize the frozen experimental contract in <= 3 sentences and one compact table (<= 6 columns).

| Parameter | Frozen Value | Invariant / Scope | Source |
| :--- | :--- | :--- | :--- |
| Hardware & Topology | | Exact GPU count, interconnect | |
| Workload & Precision | | Model, global batch, seq len, dtype | |
| Parallelism & Schedule | | DP / TP / PP / EP / CP layout | |
| Scoring Window & Warmup | | Warmup steps, measured window, rank agg | |
| Parity & Quality Gate | | Loss/grad/eval tolerance & check ID | |

## 2. Matched Baseline vs Candidate

Compare only paired, uninstrumented runs executed under identical workload invariants. Separate exploratory profiles and unmatched trials into a short note below the table.

| Trial | Control ID | Primary Rate (Spread) | Peak Memory | Parity | Disposition |
| :--- | :--- | ---: | ---: | :--- | :--- |
| Baseline | | | | | |
| Candidate | | | | | |

State FLOP convention, device reference peak, and scope whenever MFU is reported.

## 3. Single-Step Timeline Decomposition

Break down one representative steady-state step across compute, communication, synchronization, and host overhead (also supply a `stacked_bar` chart in `charts`).

| Component / Phase | Time (ms) | Share (%) | Overlap Status | Source |
| :--- | ---: | ---: | :--- | :--- |
| GPU Active Compute | | | | |
| Overlapped Communication | | | Hidden under compute | |
| Exposed Comm & Sync | | | Critical path | |
| Dataloader / Host Stall | | | Critical path | |
| Phase Split (Fwd / Bwd / Opt) | | | | |

## 4. Core Operator Families & Top Hotspots

Group dominant operator families and top individual hotspots by time share and hardware bound (also supply a `bar` chart in `charts`).

| Operator Family / Kernel | Time (ms) | Share (%) | Bottleneck Class | Source |
| :--- | ---: | ---: | :--- | :--- |
| GEMM / Linear | | | Compute / HBM | |
| Attention | | | Compute / HBM | |
| Collectives | | | Interconnect / Sync | |
| Elementwise / Norm / Loss | | | HBM / Launch | |

## 5. Module Diagnosis & Memory-Speed Arbitrage

Separate modules already near hardware saturation from modules retaining actionable headroom. Quantify memory headroom (weights, gradients, optimizer states, activations, peak reserved) and evaluate recompute, fusion, or precision trade-offs in <= 3 sentences per subsection.

| Module / Subsystem | Observed Share | Saturation Status | Remaining Headroom | Arbitrage Lever |
| :--- | ---: | :--- | :--- | :--- |
| | | Saturated / Headroom | | |

## 6. Milestone Progression & Falsified Leads

Track chronological measured milestones (also supply a `line` chart in `charts`) and retain defeated hypotheses and failed trials so future rounds do not repeat them.

| Milestone / Lead | Change Summary | Measured Result | Outcome | Why Kept or Falsified |
| :--- | :--- | ---: | :--- | :--- |
| M0 (Baseline) | | | Anchor | |
| M1 | | | Kept / Falsified | |

## 7. Retrospective Reflection & Decision Gaps

State which initial hypotheses failed against profiling data, where measurement coverage was incomplete, and the single next discriminating observation that could overturn the current decision (with cost, owner, and remaining budget).

## 8. Evidence Ledger

| Source ID | Reference | Identity (SHA-256 / OID) | Coverage & Verification |
| :--- | :--- | :--- | :--- |
| S1 | | | |
