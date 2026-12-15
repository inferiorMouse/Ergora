---
name: ergora-template-forge
description: Research, author, validate, and empirically stress-test a workflow template or Skill change in a granted workspace.
---

## Research, subtraction, and single-source wiring

Read `Feedback & Revision Notes`, the caller's request, `src/ergora/data/presets/presets.json`, shared Skills, and workspace/autopilot resolvers directly before editing. Verify any specific external API, env-var, or version behavior written into a Skill against primary documentation or source; otherwise state it as a version-independent invariant. When fixing a template or Skill defect, run a bounded grep across sibling presets for the same signature (fix coupled in-scope siblings; record out-of-scope hits as follow-up notes).
Trace the caller's input to the decision that changes. Try deletion, a Skill edit, or composing installed workflows and shared resolvers first; never fork an existing execution core or config resolver.
Create a top-level preset only for a distinct graph topology, permission boundary, or host projection/state-machine contract (`revise_from`, blind isolation). For domain instructions on the same graph, attach an opt-in shared Skill (or `optional_references` cards under `references/`).
Compare candidate topologies at matched budget: every extra leaf must change a named downstream decision for a named consumer; coupled workspace edits belong to one single-writer owner. Guard against rigid static plans that ignore runtime probes, context asymmetry across leaves, and reviewer prose rubber-stamping.

## Autonomy in execution, rigor in verification

Grant execution leaves full workspace autonomy (`workspace-task-mcp`: `write: ["workspace"]`, `shell: true`, `network: []`) to inspect code, run probes/tests, iterate, and commit cleanly without mid-run approval cages or forced `text-only` fallbacks.
Keep static base leaf prompts lean (aim `<= 12,000` UTF-8 bytes; stay within preset test ceilings and `scripts/dev/sync_presets.py` caps): keep reusable principles in shared Skills, push topic-specific diagnostic details into `optional_references`, and keep repo- or hardware-specific tactics out of generic Skills.
Pair mutable workspace leaves with a required read-only reviewer (`task-mcp`: `write: []`, `shell: false`, `review_requirement: "required"`) bound to host-captured `workspace/ws-*.md` receipts (`round_end_head`, clean status, diff, raw test/probe outputs), and wire `revise_from` to the earliest mutable leaf. Reserve hard gates for irreversible effects (push/merge/publish), explicit `--workspace-dir`, digest-bound review receipts, and clean final acceptance.

## Materialize, validate, and stress-test on real pairs

Implement the complete atomic change directly inside the granted git workspace (never return truncated stubs or invented SHA-256 digests). Legal non-standard outputs: (1) if existing presets/Skills suffice, emit `no-change` with unchanged `HEAD` and clean `git status` plus coverage proof; (2) record `incumbent: none` when no prior incumbent exists, or keep the incumbent ID with `incumbent_digest: missing` (never inventing a digest).
Resolve one repository-supported Python interpreter once, run fast targeted tests while editing, run `scripts/dev/sync_presets.py --write`, and commit atomically with clean status.
On this `HEAD` run an empirical **adversarial pair experiment** in isolated scratch outside git: plant a concrete defect (forked helper, skipped caller test, decoy patch, or dirty tree) and prove rejection; prove approval of a clean sibling without style-nit blocking; and predict how removing a leaf/Skill affects detection and latency.

## Evidence drop and stress audit

After commit (or clean `no-change`), run `scripts/dev/sync_presets.py --check`, affected pytest suites, and lint/type/hygiene checks once (repeat only if inputs change). Capture exit status immediately without masking failures or piping into `head` (`SIGPIPE`). Drop concise verbatim receipts into `$ERGORA_ROUND_EVIDENCE_DIR` with `HEAD`, `STATUS`, `CMD`, `EXIT_CODE`, topology comparison, incumbent status, and raw defect/control verdicts.
The independent auditor reads `workspace/ws-*.md`, required `workspace/evidence-*/INDEX.md` files, and frozen `repo/` at `round_end_head` via Task MCP (blocking if `workspace_repo_view_skipped`), never rubber-stamping prose or grading its own work.
