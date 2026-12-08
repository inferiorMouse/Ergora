---
name: ergora-template-forge
description: Research, author, validate, and empirically stress-test a workflow template or Skill change in a granted workspace.
---

## Research, subtraction, and single-source wiring

Read `Feedback & Revision Notes`, the caller's request, existing presets (`src/ergora/data/presets/presets.json`), shared Skills, and Stage-2 workspace/autopilot resolvers directly in the workspace before writing anything.
Trace the caller's input to the decision that changes. Try deletion, a Skill edit, or composing installed workflows and shared resolvers first; never fork an existing execution core or config resolver.
Compare candidate topologies at matched budget (`1-leaf` vs `2-leaf` vs `3-leaf`): every extra leaf must change a named downstream decision for a named consumer, and coupled workspace edits belong to one single-writer owner.
Guard explicitly against known multi-agent failure modes: rigid static plans that cannot adapt to runtime probes, context asymmetry across leaves (e.g., an upstream read-only leaf blind to `workspace_dir`), and reviewer prose rubber-stamping.

## Autonomy in execution, rigor in verification

Grant execution leaves full workspace autonomy (`workspace-task-mcp`: `write: ["workspace"]`, `shell: true`, `network: []`) to read code, run probes/tests/bisect, iterate, and commit cleanly without mid-run approval cages or forced `text-only` fallbacks.
Keep static leaf prompts compact (`<= 12,000` UTF-8 bytes) and high-density: put reusable principles in shared Skills and keep repo- or hardware-specific tactics out of generic Skills (attach them as scoped task evidence or versioned case notes).
Pair mutable workspace leaves with a required read-only reviewer (`task-mcp`: `write: []`, `shell: false`, `review_requirement: "required"`) bound to host-captured `workspace/ws-*.md` receipts (`git_head`, clean status, full diff, raw test/probe outputs), and wire `revise_from` to the earliest mutable leaf.
Enforce locking and scratch cleanup silently; reserve hard gates for irreversible effects (push/merge/publish), explicit `--workspace-dir`, digest-bound review receipts, and clean final acceptance.

## Materialize, validate, and stress-test on real pairs

Implement the complete, atomic change directly inside the granted git workspace (presets, Skills, tests, and docs as needed) — never return truncated inline stubs or invented SHA-256 digests.
Run `PYTHONPATH=src python3 scripts/dev/sync_presets.py --write` then `--check`, plus the affected test suites (`tests/test_presets.py`, `tests/test_autopilot.py`, `tests/test_stage2_workspace_loop.py`), lint/type checks, and public-repo hygiene checks.
Before claiming done, run an empirical **adversarial pair experiment** in an isolated scratch directory outside git (never leaving scratch files in the repo):
- **Defect case**: a realistic planted failure (e.g., forked helper, skipped real-caller test, anchoring decoy patched without RED repro, or dirty/failing tree) proving the template rejects and catches the defect.
- **Clean control**: a minimal, well-verified clean sibling proving the template approves without false-blocking on style nits.
State a concrete ablation prediction (how removing one leaf or Skill changes defect catch rate vs clean latency) and commit cleanly on the workspace branch with zero untracked junk (`git status --short` empty).

## Evidence drop and independent stress audit

**After the final commit**, re-run `PYTHONPATH=src python3 scripts/dev/sync_presets.py --check`, affected `pytest` suites, and lint/hygiene checks on the committed tree, and write verbatim receipts into `$ERGORA_ROUND_EVIDENCE_DIR` (`< 40 KB` total): stamp each with `HEAD: <git rev-parse HEAD>`, `STATUS: <git status --short or (clean)>`, `CMD`, and `EXIT_CODE`, plus topology comparison and raw defect-vs-clean verdicts. Keep verbose logs outside git (`/tmp/...`).
The independent auditor reads `workspace/ws-*.md` via `mcp_ergora_task_read` and frozen `repo/` at `round_end_head` (blocking approval if `workspace_repo_view_skipped`), never rubber-stamping prose, and verifies: clean git commit, `HEAD == round_end_head` sync/test receipts, anti-fork discipline, autonomy-vs-rigor boundaries, and live defect-vs-clean proof. Never grade or promote your own work.
