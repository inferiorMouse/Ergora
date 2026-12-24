---
name: ergora-optimization-report
description: Extend an evidence report with profiling decomposition, matched trials, module diagnosis and host-rendered KPIs/charts.
optional_references:
  - references/optimization-report-template.md
---

Follow the active `ergora-evidence-report` contract. Leave `html` as `""` so the host renders the offline HTML report, table of contents, KPI banner, and vector SVG charts deterministically from `markdown`, `kpis`, and `charts`.

## Visual Density & Structure

Enforce low visual density so engineers can scan decisions immediately:

- Keep every paragraph concise (at most 3 sentences). Move dense metrics into tables or bullets.
- Keep every Markdown table at most 6 columns wide and right-align numeric columns (`---:`).
- Emit structured `kpis` (3-4 headline cards) and `charts` (`stacked_bar` for step timeline share, `comparison` for matched baseline vs candidate, `bar` for top operator hotspots, and `line` for milestone progression whenever evidence supports them). Every number in `kpis` and `charts` must match `markdown` and immutable originals verbatim.

## Required Sections

Cover these eight sections in order (marking any section without granted evidence explicitly as unmeasured rather than speculating); see `references/optimization-report-template.md` for the full layout:

1. **Executive KPIs, Hard Invariants & Config Deltas**: Lead with the objective, best supported result, remaining gap, and limits. Separate **Irreducible Hard Invariants & Production-Reality Gates** (hardware budget, contracted workload/useful work, scoring window, parity/quality gates, and checkpoint/eval/real-data gates or unverified-boundary disclosures) from **Baseline Starting Defaults & Candidate Changes** (parallelism, schedule, precision, runtime/image, and pipeline/kernel choices).
2. **Matched Baseline vs Candidate**: Compare paired, uninstrumented trials by control ID, hardware, data, warmup, scoring window, and rank aggregation. Report spread/uncertainty, peak memory, numerical parity, and disposition. State the FLOP convention, device reference, and scope whenever citing MFU. Keep exploratory profiles, unmeasured edits, and unmatched runs separate.
3. **Single-Step Timeline Decomposition**: Decompose steady-state step time into GPU active compute, overlapped communication, exposed communication/sync/bubbles, dataloader/host stalls, and forward/backward/optimizer phase shares. Connect bottlenecks to observed overlap and emit a `stacked_bar` chart.
4. **Core Operator Families & Top Hotspots**: Group dominant kernel and operator families (GEMM, attention, elementwise/norm, collective, optimizer, loss) and list top hotspots with share of step time and bound classification (compute, HBM bandwidth, launch, or comm). Pair with a `bar` chart.
5. **Module Diagnosis & Memory-Speed Arbitrage**: Separate saturated modules from modules with remaining headroom. Quantify weight, gradient, optimizer, and activation memory peaks alongside recompute, fusion, offloading, or precision arbitrage margins.
6. **Milestone Progression & Falsified Leads**: Chart chronological measured milestones (`line` chart) and document defeated hypotheses, failed trials, regressions, and discarded directions with root causes.
7. **Retrospective Reflection & Decision Gaps**: Highlight invalidated assumptions, instrumentation blind spots, and the single next discriminating observation (including cost, owner, and remaining budget).
8. **Evidence Ledger**: Inventory all immutable inputs, profile traces, raw sample records, quality/parity checks, digests, and unread or unverified scope.
