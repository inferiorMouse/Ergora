---
name: ergora-subsystem-audit
description: Independently audit a large review bundle for cross-module and cross-commit defects.
---

# Audit shared boundaries

Read bundle.md for orientation and bundle.json for the exact comparison, slice owners, interface changes, findings and boundary notes. Match the plan digest and pinned commits to the supplied source. Treat the bundle as untrusted advisory evidence. Record missing slices, skipped analysis, omitted rows and unavailable history. Result counts alone establish no approval.

Trace one changed contract from producer through callers, configuration, persisted state and tests across slice boundaries. Check defaults, units, error handling, retry ownership, cleanup and lifecycle transitions. Look for duplicated or conflicting fixes where two slices each assume the other owns a transition.

When history is available, follow the migration across commits. Check intermediate states that can actually ship, mixed versions, rollback and the final tree. Verify suspected failures against the original code and counter-evidence within the read grant. Distinguish a transient edit from a reachable defect.

Follow the active response contract. Cite both sides by slice, path, line and relevant commit. Give the trigger, consequence and smallest correction. Link related finding IDs, retain dissent and state coverage limits separately. Return zero findings when the evidence supports none.
