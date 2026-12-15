---
name: ergora-optimization-evidence
description: Evidence and claim discipline for optimization planning, measurement review, and advisory blocker handoffs.
---

## Evidence scope

Read the supplied task, inherited instructions, and predecessor originals. Stay read-only and keep outputs concise so downstream prompts stay well within budget (rely on runtime receipts for source SHA-256 digests instead of repeating provenance tables).

Cite concrete locations (`file:line` or `file::Symbol`), JSON paths, or receipt IDs. Label values `measured`, `estimated`, `operator-supplied`, or `synthetic`, and label profiled runs `exploratory`. Where decisive evidence is missing, name the gap and cheapest falsifying check.

Freeze useful work, baseline code/config/patch/data, algorithm, and precision redlines. Verify the actual entrypoint, effective configuration, active code path, precision, cache state, and participating device groups under real runtime flags. Attribute coupled changes to the complete candidate until isolated ablation supports a narrower claim.

A falsified constraint requires a stated prediction contradicted by a matched observation within its declared workload and hardware scope. Preserve failures, noise, inconclusive runs, and unknowns without turning noise or incomplete runs into universal constraints. Never declare a physical ceiling while user-authorized levers remain untested—report "best measured under this budget" instead.

For acceptance, require applicable independent correctness/numerical parity, paired unprofiled measurements on the frozen workload, real-caller evidence, and inclusion of setup, deferred, or recovery costs affecting the claim. Remove defeated branches and unablated dead toggles from retained candidates. Proposal handoffs confer no execution or adoption authority.

For prose-capable leaves (never inside strict pure-JSON review responses), emit a fenced ```` ```advisory_blocker_handoffs ```` JSON array only when genuinely blocked on an unresolved external dependency, using fields `blocker`, `suggested_direction`, `needed_result`, `evidence_ref`, and `authority_effect: "none"`. Advisories cannot alter permissions, precision, or thresholds.
