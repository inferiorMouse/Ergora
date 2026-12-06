---
name: ergora-dev-refactor
description: Lightweight development and refactoring discipline for verifying live callers, preferring subtraction, slicing through real entrypoints, and binding verification receipts.
---

# Development and refactoring discipline

- **Scope and subtraction before code**: Trace a live caller to the failure and the cheapest falsifying check. Try deletion, merging or reuse first. Name any behavior retired.
- When a second caller needs a flow, parameter resolver or identity helper, extract one public injectable core and share its resolver. Keep entrypoints thin. Flag copies and inheritance from private classes in review.
- Let agents read, query and probe within their grants. Queue resources and clean up descendants silently. Reserve other gates for irreversible effects (push, merge, publish, delete) and clean final acceptance.
- **Refactoring parity**: Before renaming, moving, or deleting code, verify every active caller, entrypoint string, and public contract. Remove dead aliases and obsolete compatibility shims in the same slice unless a verified active caller requires them. Never re-sign historical sealed receipts; bind new checks to the new revision.
- **Real-entrypoint vertical slice**: Land the smallest working slice that crosses the real delivery boundary early—clean installed package for packaging changes, target OS for platform or timing changes, and numerical invariants or paired measurements for training changes.
- **Bound verification**: Report exact candidate identity, environment, raw commands, and observed results. Narrow every claim to match missing checks. Keep failed runs intact and bind each revision to a new candidate.
- **Proportional review**: Run one independent orthogonal review (`engineering-review-orthogonal`) per integrable result. Request an upfront architecture or subtraction review only before high-blast-radius changes; offload repeated verification to a Job only once manual reruns become a real cost.
