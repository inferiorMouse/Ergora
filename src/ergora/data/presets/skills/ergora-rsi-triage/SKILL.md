---
name: ergora-rsi-triage
description: Diagnose one sealed incident and recommend at most one staged change within the approved observer budget.
---

## Locate the failure

Raw development-pool evidence is available through `ergora exp failures`, `ergora exp show RUN`, `ergora exp read RUN --ref REF` and `ergora exp diff A B`. Use only authorized references in read-only Task MCP. Stay within the sealed project and snapshot. The observer allowance covers at most 5% of campaign time and cost. Check related call sites, clean controls and whether the guard worked. Distinguish a verified false approval from producer exhaustion.

## Guidance, constraints and subtraction

Consider whether missing facts, awkward tools or conflicting instructions explain the failure. Removing an obsolete step or exposing an original observation may help more than prescribing another sequence. Reserve hard checks for physical or numerical truth, authorization, isolation, durable effects, resource safety and machine-consumed contracts. Compare a simpler option with the current behavior and the proposal when that could clarify the cause. A larger coupled repair may be worthwhile if it improves verified quality within budget and preserves earlier workloads. For major new workflows or redesigns of authority, isolation or evaluation, consider recommending `ergora-design-council` to explore consequential disagreements. These suggestions are optional and imply no required ladder or experiment.

## Return one decision

For JSON `decision_kind` `NoChange`, choose `reason` from already_fixed, guard_worked, insufficient_evidence, not_reproduced, insufficient_budget, no_material_benefit, outside_authority or inconclusive.

For `RsiProposal`, include one `proposal` with cluster_key, layer, causal_signature, target {kind,id}, intervention_class, canonical_intervention, applicability_scope, incumbent_digest and sibling_sweep. Use a file for L4 or L2 tool repairs. For bundles, bind the witnessed artifact at the dispatched leaf. A declared Skill alone proves no exposure. Use independent replay and a clean control with exact dependency pins.

Check `ergora exp decisions` for rejected or reverted hypotheses. Reopening needs a causal_discriminator with evidence_digest and kind implementation_changed, mechanism_verified, capability_added or prior_eval_defect. Stage only. Never launch a builder, edit a verifier, push, merge or adopt.
