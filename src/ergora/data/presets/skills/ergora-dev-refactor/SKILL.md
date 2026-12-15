---
name: ergora-dev-refactor
description: Development and refactoring discipline for active-caller verification, subtraction, real-entrypoint slicing, and bound receipts.
---

# Development and refactoring discipline

- **Scope and subtraction before code**: Trace a live caller to the failure and cheapest falsifying check. Try deletion, merging, or reuse first, and name retired behavior.
- **Single semantic owner**: When a second caller needs a flow, resolver, or identity helper, extract one public injectable core and keep entrypoints thin.
- **No unablated toggles or dead fast paths**: Every new env var, opt-in toggle, or optimization path must have a verified active caller under real runtime flags (speculative future retention requires explicit human approval), standalone attribution for any claimed gain, and real-entrypoint tests. Stop stacking guards around a broken invariant; fix or delete at the semantic owner.
- **Refactoring parity**: Verify active callers, entrypoints, and public contracts before moving or deleting code; remove dead aliases and shims in the same slice. Keep README entries as concise pointers rather than copying mutable config constants. Never re-sign historical receipts.
- **Real-entrypoint vertical slice**: Cross the real delivery boundary early (clean install, target OS, or paired measurements). Narrow claims whenever checks are missing, and reserve hard gates for irreversible effects and final acceptance.
