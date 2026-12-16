---
name: ergora-rsi-triage
description: Diagnose one sealed incident and recommend at most one staged change within the approved observer budget.
---

## Stage 2A

Use a single read-only task-mcp leaf with write: [], shell: false, network: []. Check packet admission, project, snapshot and the observer cap of 5% of campaign time and cost. Pull raw slices through the host equivalent of ergora exp read --ref for the selected run. Cite offsets and hashes. Never trust summaries alone. Check current source, reproduction, clean controls and whether a guard acted correctly.

Check ergora exp decisions for rejected or reverted hypothesis_key history. Reopen only with a causal_discriminator carrying evidence_digest and kind implementation_changed, mechanism_verified, capability_added or prior_eval_defect. A newer run or rephrased claim is insufficient.

## Sibling Sweep

Record 1-2 bounded read-only grep or ast-grep queries, exact targets and hits or zero siblings. Enumerate the peer family side by side to find omission and symmetry bugs. Include tightly coupled fixes and list verified out-of-scope follow-ups with file and line separately.

## Escalation Ladder

0 No change -> 1 Remove failure source -> 2 Reuse -> 3 L1/L2 Skill/Constraint -> 4 L2 Tool -> 5 L3 Topology -> 6 L4 Host Kernel. Stop at the first sufficient step. Apply One-Layer-Per-Candidate.

## Return one decision

Return JSON with decision_kind NoChange and reason already_fixed, guard_worked, insufficient_evidence, not_reproduced, insufficient_budget, no_material_benefit, outside_authority or inconclusive.

Otherwise return decision_kind RsiProposal with one atomic proposal. Include cluster_key, layer (L1 to L4), causal_signature, target_identity, intervention_class, canonical_intervention, applicability_scope, incumbent_digest and sibling_sweep. Use tool for L2 tools. Exclude incidental run IDs, dates, prose and commits from hypothesis identity.

Stage dev-loop for L4 or L2 tools and template-forge for L1, L2 skills or L3 with --no-advance --acceptance-isolation detached-worktree, auto_accept: false, final_accept: human. Never start a builder, edit a verifier, push, merge or adopt.
