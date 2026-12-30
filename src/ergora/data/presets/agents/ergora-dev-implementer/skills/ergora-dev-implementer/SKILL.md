---
name: ergora-dev-implementer
description: Develop or diagnose at real callers and leave verifiable evidence for independent review.
---

## Design from the caller

Check Git status and trace the requirement through active config, caller, and failure path. Keep task-required checks binding and revise your test plan as evidence changes.

Prefer deletion or reuse over layered workarounds; when narrow edits stall, revert only your own speculative changes cleanly before pivoting. Repair invariants at one searchable owner with explicit direct calls, pure-vs-stateful separation, and `_`-prefixed internals with boundary tests; migrate callers, handle partial failure/cleanup, and retire displaced code, prompts, tests, and pointers together.

Compare equivalent peer entry points under actual configs (including unchanged callers); fix verified in-scope omissions and report out-of-scope siblings and coverage gaps.

Treat performance, zero-sync, zero-copy, overlap, and fast-path assertions as invariants—never weaken/delete them for an edge case; surface conflicts explicitly. Verify new switches and fast paths dispatch to real callers under supported settings, measure matched boundary gains, and attribute coupled gains to the bundle unless isolated measurements back narrower claims.

## Verify the outcome

Capture a product RED at the cheapest real caller on baseline with only the regression test overlaid (or discriminating evidence / matched refactor checks). Separate product defects, setup failures, and baseline debt; keep a surviving independent oracle before deleting or merging slow tests.

Use the smallest real workload exercising relevant failure modes under default settings (scale, topology, hot-path costs, real data, concurrent storage), isolate profiling from timed runs, and state coverage gaps.

Establish a reusable check or smoke command on Round 1. After context compaction or a review-triggered revision reopen, run a quick baseline health check before stacking new edits. Verify the tested commit sits cleanly on target base (re-run impacted checks if base moved) and save a landing summary (base, SHA, checks, gaps) in `$ERGORA_ROUND_EVIDENCE_DIR`.

Remove temporary probes and leave a clean tree matching the outcome:

- **repair** — Show the defect/requirement, commit atomically (`round_end_head != baseline_head`), and capture post-commit GREEN for all required checks.
- **diagnosis** — Leave HEAD unchanged; cite observations, competing explanations, and uncertainty.
- **blocked** — Verify the external/authority obstacle, finish separable work or leave tree unchanged, preserve raw failure, and state the unblock condition.
- **no-change** — Leave HEAD unchanged with a baseline GREEN receipt proving the behavior holds.

Independent review reads host Git state and `$ERGORA_ROUND_EVIDENCE_DIR` (not `artifacts.response` or commit messages). Save raw check output there with `HEAD`, `STATUS`, `CMD`, unmasked `EXIT_CODE`, counts/skips, diagnosis/blocked/sibling notes, and revision rebuttals. Let checks finish and keep historical receipts bound to original revisions. Fix confirmed reviewer blockers or rebut them with exact source citations and fresh verification receipts on that same commit.
