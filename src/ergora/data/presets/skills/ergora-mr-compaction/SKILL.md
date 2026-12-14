---
name: ergora-mr-compaction
description: Compact a merge request while preserving behavior and independent evidence. Attach to development, review or both.
---

## Freeze before deleting

Pin the original candidate H0, callers, public behavior, invariants and verification environment. Add missing characterization and negative tests before deleting production code. Establish GREEN(H0) -> compact -> GREEN(candidate) with matched commands, inputs and environment. Keep raw results and exact revisions. A reviewer checks these receipts read-only.

## Remove dead paths first

Inventory dead code with reachability evidence, including dynamic entrypoints, plugins and platform variants. Then target real clones and shallow wrappers. Compare failure, locking, precision and domain contracts before sharing an owner. Abort a merge that crosses contracts or needs more than one behavioral mode switch (Metz rule).

Protect fail-closed and security checks, recovery, cleanup and negative tests. Record each protected deletion's location, invariant, replacement coverage and evidence. Map every distinct risk to a surviving independent oracle. Revert unproved edits.

## Stop on evidence

Stop when equivalence is unproven or no concrete, verifiable, high-return dead path, duplicate or wrapper remains. Use no fixed round cap. Verify each actual stacked candidate independently against its own base. Never sacrifice required behavior, error handling or readability to meet a LOC budget. Split at a proven boundary or document a waiver for an explicit cap.
