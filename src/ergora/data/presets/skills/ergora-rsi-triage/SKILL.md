---
name: ergora-rsi-triage
description: Diagnose one sealed incident and recommend at most one staged change within the approved observer budget.
---

## Stage 2A

Use one read-only task-mcp leaf with write: [], shell: false, network: []. Check admission, project, snapshot and the observer cap of 5% of campaign time and cost. Read original evidence with ergora exp read --ref. Cite offsets and hashes. Check reproduction, clean controls and whether a guard worked.

Check ergora exp decisions for rejected or reverted hypothesis_key history. Reopen only with a causal_discriminator carrying evidence_digest and kind implementation_changed, mechanism_verified, capability_added or prior_eval_defect. Rewording is insufficient.

## Sibling Sweep

Record 1-2 bounded read-only grep or ast-grep queries, targets and hits or zero siblings. Compare peers for omissions. Include coupled fixes and list verified out-of-scope findings with file and line.

## Escalation Ladder

0 No change -> 1 Remove failure source -> 2 Reuse -> 3 L1/L2 Skill/Constraint -> 4 L2 Tool -> 5 L3 Topology -> 6 L4 Host Kernel. Stop at the first sufficient step. Apply One-Layer-Per-Candidate.

## Return one decision

Return JSON with decision_kind NoChange and reason already_fixed, guard_worked, insufficient_evidence, not_reproduced, insufficient_budget, no_material_benefit, outside_authority or inconclusive.

Otherwise return decision_kind RsiProposal with one proposal. Include cluster_key, layer, causal_signature, target {kind,id}, intervention_class, canonical_intervention, applicability_scope, incumbent_digest and sibling_sweep. Use file for L4 or L2 tool. Select workflow, agent or skill by witnessed tree digest at a dispatched leaf. Require independent replay and control with exact dependency pins (--dep). Adoption changes custody only. Unread skills and declared digests give no exposure.

Check exp feedback evidence for quality_escape. Require a verified verdict and independent evidence for false approvals. Count exhausted producer loops separately. Review-only objections can detect real defects.

Stage dev-loop for L4 or L2 tools and template-forge otherwise with --no-advance, auto_accept: false, final_accept: human. For template-forge add --human-gate root/adversarial-stress-auditor. Record the host check receipt at that gate before resuming. Pair --acceptance-isolation detached-worktree with --acceptance-arg. Never launch a builder, edit a verifier, push, merge or adopt.
