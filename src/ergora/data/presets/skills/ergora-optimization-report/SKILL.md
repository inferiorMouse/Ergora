---
name: ergora-optimization-report
description: Extend an evidence report with profiling decomposition, matched trials, module diagnosis and host-rendered KPIs/charts.
optional_references:
  - references/optimization-report-template.md
---

Follow `ergora-evidence-report`: leave `html` as `""` for deterministic host rendering, keep tables right-aligned, and emit structured `kpis` (3-4 cards) plus `charts` (`stacked_bar`, `comparison`, `bar`, `line`) matching `markdown` and originals verbatim.

## Section Checklist

Omit empty subsections (disclose missing evidence instead of placeholders) and follow `references/optimization-report-template.md` for table layout:

1. **Executive KPIs, Hard Invariants & Config Deltas** — Objective, best result, gap, limits; separate irreducible hard invariants and production-reality gates (or unverified disclosures) from baseline defaults and candidate changes.
2. **Matched Baseline vs Candidate** — Paired uninstrumented trials on identical controls with spread, peak memory, parity, disposition, and MFU FLOP/peak convention; explicitly separate matched trials from unmatched exploratory runs/profiles and unmeasured candidate edits.
3. **Single-Step Timeline Decomposition** — Steady-state GPU compute, overlapped/exposed comm, host/dataloader stalls, and fwd/bwd/opt shares (`stacked_bar`).
4. **Core Operator Families & Top Hotspots** — Dominant families (GEMM, attention, elementwise/norm, collective, optimizer, loss) and top hotspots by share and bound class (`bar`).
5. **Module Diagnosis & Memory-Speed Arbitrage** — Saturated vs headroom modules; weight/grad/optimizer/activation peaks and recompute, fusion, offload, or precision margins.
6. **Milestone Progression & Falsified Leads** — Restrict quantitative `line` progression charts to comparable measured milestones only; log defeated hypotheses, regressions, and discarded leads with root causes.
7. **Retrospective Reflection & Decision Gaps** — Invalidated assumptions, blind spots, and the next discriminating observation (cost, owner, remaining budget).
8. **Evidence Ledger** — Immutable inputs, traces, raw samples, parity checks, digests, and unread/unverified scope.
