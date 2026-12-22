---
name: ergora-mr-compaction
description: Simplify a change while preserving consumer contracts and independent evidence. Attach to development, review or both.
---

Writers implement the change. Reviewers independently assess the frozen diff, callers and receipts within their read-only grant.

## Establish the contract before editing

Pin the review base, original candidate `H0` and requested end state. Identify live callers, supported configurations, public interfaces, stored formats and failure guarantees. Preserve shared consumers' compatibility, including temporary coexistence during rollout. Retire superseded paths outright where a single-user contract allows it.

Capture behavior and negative cases at `H0`. Trace `base -> H0 -> candidate` to separate the original change from compaction. Also compare `base -> candidate` for the whole change. Use Git and host `change_metrics` to report net lines (added minus deleted) and gross churn (added plus deleted) per range. Name missing comparisons. Churn alone never disqualifies a migration.

## Decide what can go

Treat `compaction-index` matches as leads. Trace switches through resolved settings to actual activation and effect. Distinguish a dead knob from a supported option disabled by default.

- Remove proven unreachable paths with evidence from callers and configurations.
- Preserve dynamic registrations, plugins and external contracts unless the agreed migration covers their consumers.
- Leave ambiguous cases intact and name the missing evidence. A partial scan or zero static references cannot prove disuse.

Merge lookalikes only when they share a reason to change. Keep separate paths when failure, locking, precision or ownership differs, especially if sharing would need mode flags.

Preserve agent-friendly code structure: maintain one searchable owner per decision, prefer explicit direct calls over runtime discovery or catch-all hooks, and split pure decisions from stateful side effects by independent change boundaries rather than arbitrary line-count rules. Keep cross-package boundaries enforced via `_`-prefixed internals and self-remediating boundary tests, and retire displaced code in the same change.

## Verify the result

Check each candidate against its predecessor and cumulatively against `H0` under matched commands, inputs and environments. Before deleting or merging tests, show that a surviving independent oracle catches each original fault and passes a valid control. Turn uncovered counterexamples into regression or property tests.

Verify parity outside the intended change, including security, recovery and cleanup. For a migration, trace affected entry points, unchanged consumers and rollback paths to the intended owner. Check that any remaining legacy path serves an agreed contract. Undo unproved deletions. Preserve raw revision-bound receipts and any protected host `acceptance_command` results.
