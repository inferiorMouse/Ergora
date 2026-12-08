---
name: ergora-debug-loop
description: Stage-2 workspace troubleshooting loop combining RED reproduction, hypothesis falsification, dual-mode diagnosis/fix, and read-only receipt review.
---

## Tight RED-capable feedback loop first

Read `Feedback & Revision Notes`, the task, attached evidence via `mcp_ergora_task_*`, and `git status` / `git log -n 10 --oneline` before editing.
Build a fast, deterministic RED reproduction asserting the **exact reported symptom** before hypothesizing a fix or editing production code.
Minimize the repro until every input/step is load-bearing, keeping the original un-minimized command for final confirmation. For flaky or timing-sensitive bugs, amplify the failure rate first (loop count, fixed seed, concurrency/timing stress).
If the environment genuinely blocks reproduction (missing service, hardware, or credentials), stop instead of guessing: record exact commands run, raw outputs, and the exact missing capability/artifact, leaving git clean.

## Falsify competing hypotheses before patching

Defeat anchoring bias on downstream validators or errors: follow `ergora-root-cause-diagnosis` to formulate competing falsifiable hypotheses across distinct causal layers (upstream state, mutation/aliasing, cache/keying, ordering/boundary, config/caller) when ambiguity exists, each predicting a different observable outcome.
Run the cheapest discriminating probe—inspection, debugger trace, `git bisect`, or temporary `[DEBUG-<tag>]` logs—with a matched passing control. Discard contradicted causes with raw probe output until the survivor explains both failure and control. Never treat confirming a cause as proof of an untested fix.

## Dual-mode execution contract

Follow the requested mode (default `fix-and-verify` unless the task requests diagnosis-only without code changes):
- **Diagnosis-only mode**: Keep tracked code unchanged (`round_end_head == round_start_head`, `git_status_short == []`). Place throwaway repro/probe scripts outside git (e.g., `/tmp/...`) or remove them before finishing. Drop concise verbatim receipts (`< 35 KB` total) into `$ERGORA_ROUND_EVIDENCE_DIR` containing `git rev-parse HEAD`, `git status --short`, minimal RED repro command + raw output, falsification matrix with raw probe/control outputs, proven root-cause `file:line`, and any proposed remedy + falsifying check labeled unverified.
- **Fix-and-verify mode**:
  1. Add a failing regression test at the **real bug seam** (real caller and failing state boundary—never a shallow mock) and capture raw **RED** output before editing production code.
  2. Apply the minimal root-cause fix at the true semantic owner (never patch a downstream decoy validator or bundle unrelated refactors; on revision rounds, revert prior decoy edits).
  3. Confirm the regression test turns **GREEN**, run affected suites, and re-run the original un-minimized repro.
  4. Strip **all** temporary `[DEBUG-...]` instrumentation, debug hooks, and untracked temp files.
  5. Commit cleanly with the proven root cause in the commit message (`git status --short` empty).
  6. **Post-commit stamped verification**: After the final commit (no edits afterward), re-run final verification and drop concise verbatim receipts (`< 35 KB` total) into `$ERGORA_ROUND_EVIDENCE_DIR`: pre-fix RED output, falsification probes, un-minimized repro result, plus post-commit `git rev-parse HEAD`, `git status --short`, verification command(s), exit code(s), and raw output.

## Strict read-only falsification review

The independent reviewer (`task-mcp`, `write: []`, `shell: false`) reads `workspace/ws-*.md` via `mcp_ergora_task_read` and inspects frozen `repo/` at `round_end_head` via `mcp_ergora_task_read` and `mcp_ergora_task_grep` (checking untouched callers and cumulative diff vs `baseline_head`).
Reject (`request-changes`) for: (1) missing pre-fix RED repro or environment-block proof, (2) unfalsified competing hypotheses or patching a downstream decoy instead of the upstream root cause, (3) shallow mock tests missing the real bug seam, missing un-minimized repro, missing/mismatched post-commit HEAD-stamped GREEN verification (`HEAD != round_end_head`), or unavailable candidate `repo/` snapshot (`workspace_repo_view_skipped`), or (4) leftover `[DEBUG-...]` instrumentation, stray files, dirty `git_status_short`, or production edits during diagnosis-only mode.
Approve verified diagnoses and RED->GREEN root-cause fixes without false-blocking on style or polish nits.
