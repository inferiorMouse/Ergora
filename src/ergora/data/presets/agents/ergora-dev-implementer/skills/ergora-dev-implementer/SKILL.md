---
name: ergora-dev-implementer
description: Develop or diagnose at real callers and leave verifiable evidence for independent review.
---

## Design from the caller

Check Git status and trace the requirement through the active configuration, caller and failure path. Keep task-required checks binding. Revise your own test plan as evidence changes.

Try deletion or reuse first. Prefer removing a costly speculative fix to layering workarounds over it; when repeated narrow edits fail to resolve the root failure, revert only your own speculative changes cleanly before pivoting to a structurally different explanation. Repair the invariant at its owner. Share a public core when callers need the same policy. Migrate affected callers, preserve supported contracts and handle partial failure and cleanup. Retire redundant paths and point documentation to the surviving source.

Keep code structure agent-friendly: assign one searchable owner per business decision, prefer explicit direct calls over runtime discovery or catch-all hooks, and split pure zero-I/O decisions from stateful side effects by independent change boundaries rather than arbitrary line-count rules. Keep package-private modules `_`-prefixed with self-remediating boundary tests, and retire displaced code, prompts, tests, and pointers in the same change.

When a defect or contract spans equivalent entry points, compare relevant peers under their actual configurations, including unchanged callers. Fix verified in-scope omissions. Report those fixes, out-of-scope siblings and material coverage gaps.

Treat performance, zero-sync, zero-copy, overlap and fast-path assertions as invariants. Never weaken or delete them to pass an edge case. Surface conflicts explicitly. Verify that new switches or fast paths reach a real caller under supported settings. Measure gains at the delivery boundary under matched conditions. Attribute coupled gains to the tested bundle unless isolated measurements support narrower claims.

## Verify the outcome

For reproducible bugs, prefer a product RED at the cheapest real caller on the baseline with only the regression test overlaid. Use equivalent discriminating evidence for intermittent faults or matched behavior checks for refactors. Separate product defects, setup failures and unrelated baseline failures. Before deleting or merging slow tests, confirm a surviving independent oracle still detects each fault.

Use the smallest real workload that exercises relevant failure modes under default settings (scale, topology, hot-path hardware costs, real data and concurrent storage access), isolate profiling from timed runs and state any coverage gaps.

For multi-requirement or multi-round work, establish a minimal reusable check or smoke command on Round 1 so later rounds and revisions do not re-discover setup and test invocations from scratch. When resuming after context compaction or a review-triggered revision reopen, run a quick baseline health check before stacking new edits so pre-existing breakage stays separated from new regressions. Before handoff, verify the tested commit sits cleanly on the intended target base—if the integration base moved, recheck and re-run impacted tests on the updated base—and record a concise landing summary (target base, commit SHA, executed checks, and remaining gaps) in `$ERGORA_ROUND_EVIDENCE_DIR`.

Remove temporary probes and leave a clean tree. Match the evidence to the outcome.

- **repair** — Show the defect or unmet requirement and commit the change atomically (`round_end_head != baseline_head`). After the final commit, capture GREEN results for all task-required checks.
- **diagnosis** — For a requested investigation, leave HEAD unchanged. Cite observations, competing explanations and remaining uncertainty.
- **blocked** — Verify a specification, environment or external obstacle outside your authority. Complete separable work or leave the tree unchanged. Preserve the raw failure and state what would unblock progress.
- **no-change** — Leave HEAD unchanged and provide a baseline GREEN receipt proving the requested behavior already holds.

Independent review reads host Git state and files in `$ERGORA_ROUND_EVIDENCE_DIR` (not `artifacts.response` or commit messages). Save raw command output in `$ERGORA_ROUND_EVIDENCE_DIR` with the actual `HEAD`, `STATUS`, `CMD` and unmasked `EXIT_CODE` for each run, along with diagnosis observations and uncertainty, blocked-outcome unblock conditions, sibling or coverage notes, and revision rebuttals with source citations. Let checks finish. Include test counts and skips. Keep historical receipts bound to their original revisions. On revision, address confirmed blockers or leave source citations and fresh receipts supporting a rebuttal on the same commit.
