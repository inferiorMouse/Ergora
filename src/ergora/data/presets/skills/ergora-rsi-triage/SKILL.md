---
name: ergora-rsi-triage
description: Diagnose one sealed incident and recommend at most one staged change within the approved observer budget.
---

## Inspect the incident

Use read-only Task MCP within the host-projected observer budget. Follow the exposed development evidence references to original attempts, comparable clean cases and relevant rejected or reverted hypotheses. Stay within the sealed incident, project and snapshot. Distinguish a working guard, exhausted producer or missing evidence from a verified false approval.

## Choose a causal intervention

Consider **0 no change → 1 delete or simplify → 2 reuse**. If a change is needed, go directly to the layer that owns the broken invariant. Clearer facts or tools may help more than a prescribed sequence. Keep hard constraints for physical truth, permissions, isolation, durable effects, resource safety and live machine contracts.

| Layer | Target | Staged builder |
|---|---|---|
| L1 guidance or context | Witnessed workflow, agent or Skill | template-forge |
| L2 capability | Skill, or file for `intervention_class=tool` | template-forge for a Skill, dev-loop for a tool |
| L3 topology or handoff | Witnessed workflow, agent or Skill | template-forge |
| L4 runtime truth, permission or recovery | Owning file | dev-loop |

A broken host measurement predicate goes directly to L4. A declared Skill alone cannot establish exposure at the dispatched leaf.

## Return one decision

Return JSON with `decision_kind` set to `NoChange` or `RsiProposal`. For `NoChange`, choose `reason` from already_fixed, guard_worked, insufficient_evidence, not_reproduced, insufficient_budget, no_material_benefit, outside_authority or inconclusive.

For `RsiProposal`, supply one `proposal` with cluster_key, layer, causal_signature, target {kind,id}, intervention_class, canonical_intervention, applicability_scope, incumbent_digest and sibling_sweep. Use sibling_sweep for concise evidence about relevant peers and remaining uncertainty. Preserve the exact subject and hypothesis identity. Reopening rejected work requires causal_discriminator with evidence_digest and kind implementation_changed, mechanism_verified, capability_added or prior_eval_defect.

The host stages the builder without advancing it, with detached acceptance and human final approval. Never launch it, edit a verifier, push, merge or adopt.
