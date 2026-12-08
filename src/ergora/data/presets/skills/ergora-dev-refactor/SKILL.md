---
name: ergora-dev-refactor
description: Development and refactoring discipline for active-caller verification, subtraction, real-entrypoint slicing, and bound receipts.
---

# Development and refactoring discipline

- **Scope and subtraction before code**: Trace a live caller to the failure and cheapest falsifying check. Try deletion, merging, or reuse first, and name retired behavior.
- **Single semantic owner**: When a second caller needs a flow, resolver, or identity helper, extract one public injectable core and keep entrypoints thin. Flag copies and private-class inheritance in review.
- **No unablated toggles or dead fast paths**: Every new env var, opt-in toggle, or optimization path must have a verified active caller under real runtime flags (speculative future retention requires explicit human approval), standalone attribution for any claimed gain, and tests through the real entrypoint rather than synthetic guard mirrors. Reopen retention immediately on the first guard disabling the claimed workload; when a second guard against the same invariant is needed, stop stacking guards and redesign or delete at the semantic owner.
- **Refactoring parity**: Verify active callers, entrypoints, and public contracts before moving or deleting code; remove dead aliases and shims in the same slice. Keep README entries as concise pointers instead of copying mutable config constants. Never re-sign historical receipts.
- **Real-entrypoint vertical slice & bound verification**: Cross the real delivery boundary early (clean install, target OS, or paired measurements). Report exact candidate identity, environment, raw commands, and observed results; narrow claims to match missing checks. Keep hard gates for irreversible effects and clean final acceptance while letting exploration run freely within grants.
- **Proportional review**: Run one independent review at the integration or merge boundary (e.g., `engineering-review` or the workflow's required reviewer), proportional to risk.
