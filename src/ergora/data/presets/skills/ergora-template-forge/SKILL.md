---
name: ergora-template-forge
description: Research, author, validate, and empirically stress-test a workflow template or Skill change in a granted workspace.
---

## Research, subtraction, and single-source wiring

Read `Feedback & Revision Notes`, the caller's request, existing presets (`src/ergora/data/presets/presets.json`), shared Skills, and workspace/autopilot resolvers directly before writing anything.
Trace the caller's input to the decision that changes. Try deletion, a Skill edit, or composing installed workflows and shared resolvers first; never fork an existing execution core or config resolver.
Compare candidate topologies at matched budget (`1-leaf` vs `2-leaf` vs `3-leaf`): every extra leaf must change a named downstream decision for a named consumer; coupled workspace edits belong to one single-writer owner.
Guard against rigid static plans that ignore runtime probes, context asymmetry across leaves (e.g., an upstream read-only leaf blind to `workspace_dir`), and reviewer prose rubber-stamping.

## Autonomy in execution, rigor in verification

Grant execution leaves full workspace autonomy (`workspace-task-mcp`: `write: ["workspace"]`, `shell: true`, `network: []`) to read code, run probes/tests/bisect, iterate, and commit cleanly without mid-run approval cages or forced `text-only` fallbacks.
Keep static leaf prompts compact (`<= 12,000` UTF-8 bytes) and high-density: put reusable principles in shared Skills and keep repo- or hardware-specific tactics out of generic Skills (attach them as scoped task evidence or versioned case notes).
Pair mutable workspace leaves with a required read-only reviewer (`task-mcp`: `write: []`, `shell: false`, `review_requirement: "required"`) bound to host-captured `workspace/ws-*.md` receipts (`git_head`, clean status, full diff, raw test/probe outputs), and wire `revise_from` to the earliest mutable leaf.
Enforce locking and scratch cleanup silently; reserve hard gates for irreversible effects (push/merge/publish), explicit `--workspace-dir`, digest-bound review receipts, and clean final acceptance.

## Materialize, validate, and stress-test on real pairs

Implement the complete, atomic change directly inside the granted git workspace (presets, Skills, tests, and docs as needed) — never return truncated inline stubs or invented SHA-256 digests. Legal non-standard outputs: (1) if existing presets/Skills suffice, emit `no-change` with unchanged `HEAD` and clean `git status` plus coverage proof; (2) if no prior incumbent exists, record `incumbent: none`; if a known incumbent's digest is unavailable, keep its identity and record `incumbent_digest: missing` without inventing a digest.
Run `PYTHONPATH=src python3 scripts/dev/sync_presets.py --write` then `--check`, plus the affected test suites (`tests/test_presets.py`, `tests/test_autopilot.py`, `tests/test_stage2_workspace_loop.py`), lint/type checks, and public-repo hygiene checks.
Before claiming done, run an empirical **adversarial pair experiment** in isolated scratch outside git (leaving zero scratch files in git):
- **Defect case**: a planted failure (forked helper, skipped real-caller test, anchoring decoy patched without RED repro, or dirty/failing tree) proving rejection.
- **Clean control**: a minimal verified sibling proving approval without style-nit false-blocking.
State a concrete ablation prediction (how removing one leaf/Skill shifts defect catch rate vs clean latency) and commit cleanly (`git status --short` empty, or unchanged `HEAD` for `no-change`).

## Evidence drop and stress audit

**After the final commit** (or `no-change` cleanup), re-run `sync_presets.py --check`, affected `pytest`, and lint/hygiene checks to completion without exit-masking (`|| true` or piped truncators like `cmd | head` that can abort via `SIGPIPE`), capture exit status immediately, and drop verbatim receipts (`< 40 KB`) into `$ERGORA_ROUND_EVIDENCE_DIR` stamped with `HEAD`, `STATUS`, `CMD`, `EXIT_CODE`, topology comparison, incumbent status, and raw defect-vs-clean verdicts. Keep verbose logs in a temporary directory outside git.
The independent auditor reads `workspace/ws-*.md` via `mcp_ergora_task_read` and frozen `repo/` at `round_end_head` (blocking if `workspace_repo_view_skipped`), never rubber-stamping prose, verifying clean commit (or valid `no-change`), `HEAD == round_end_head` receipts, anti-fork discipline, autonomy-vs-rigor boundaries, and live defect-vs-clean proof. Never grade or promote your own work.
