---
name: ergora-design-rfc-review
description: Review an RFC before committing to a new interface, ownership boundary, or hard-to-reverse change.
---

## Trace the decision

Trace representative real callers from entry points to the owner of the behavior. State the callers' decisions, current outcomes, and cheapest observation that would justify changing it. Check the candidate revision and its live callers before relying on a diagram or prior decision.

Try retaining the behavior, deleting a rule, or merging with its owner. Compare caller outcomes, recommend the smallest sufficient change, and name the observation that would reopen a deferred option. Verify new gateways against existing peers and challenge any gate, cap, or access restriction that obstructs required probes without protecting an irreversible effect, physical resource, or final acceptance check.

Follow normal calls and the highest-consequence failure path. Identify affected callers, persisted state or in-flight work, recovery owner, and rollback target; if rollback cannot restore prior behavior, name the irreversible step and required pre-change evidence.

Include an RFC recommendation (accept, revise or defer) inside your response while preserving the caller's native review `decision` (`approve` or `request-changes`) and findings schema. Cite representative callers, decisive evidence, falsifying check, and smallest implementation slice.
