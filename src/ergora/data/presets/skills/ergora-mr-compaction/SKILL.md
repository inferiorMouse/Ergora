---
name: ergora-mr-compaction
description: Compact a merge request while preserving behavior and independent evidence. Attach to development, review or both.
---

## Freeze before deleting

Pin the original candidate `H0`, callers, public behavior, invariants, and verification environment. Add missing characterization and negative tests before deleting production code. Establish `GREEN(H0) -> compact -> GREEN(candidate)` with matched commands, inputs, and environment, preserving raw receipts and exact revisions for read-only review.

## Remove dead paths first

Inventory dead code with reachability evidence (including dynamic entrypoints, plugins, and platform variants), then target real clones and shallow wrappers. Compare failure, locking, precision, and domain contracts before merging owners; abort a shared abstraction that crosses contracts or requires mode flags to toggle divergent behaviors.

Protect fail-closed/security checks, recovery, cleanup, and negative tests. Record each protected deletion's location, invariant, replacement coverage, and evidence, mapping every distinct risk (crash/OOM recovery, race, boundary, persisted-format, numerical/distributed, platform, pinned repro) to a surviving independent oracle. Revert unproved edits.

## Stop on evidence

Stop when equivalence is unproven or no verifiable, high-return dead path, clone, or wrapper remains (use no fixed round cap). Verify each stacked candidate against its own base. Never sacrifice required behavior, error handling, or readability for a LOC budget; split at a proven boundary or document an audited waiver for an explicit cap.
