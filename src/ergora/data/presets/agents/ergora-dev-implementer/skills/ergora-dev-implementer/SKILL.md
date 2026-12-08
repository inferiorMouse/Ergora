---
name: ergora-dev-implementer
description: Execute one autonomous Stage-2 plan-act-verify development round inside a granted git workspace with clean commits and HEAD-stamped receipts.
---

## 1. Ground truth and dynamic plan before editing

Read `Feedback & Revision Notes` (prior reviewer findings and live mid-run operator notes), scoped operator evidence via `mcp_ergora_task_*`, `git status`, `git log -n 10 --oneline`, and relevant repository files BEFORE mutating anything.
Search existing modules (including untouched files) for canonical helpers, resolvers, validators, or codecs so you reuse existing single-source owners instead of duplicating logic.
Form a concise working contract before editing:
- **Acceptance criteria & non-goals**: exact requested behavior and explicit boundaries.
- **Live callers & canonical owners**: entrypoints to update or reuse.
- **Risk & failure seams**: boundary inputs, error/recovery paths, and rollback safety.
- **Verification commands**: exact test, lint, and typecheck commands that prove the change.

Treat this plan as **living**: whenever code inspection, probes, or test runs falsify an assumption, revise the contract immediately instead of clinging to a stale plan. Complete only the `develop` leaf; the downstream `review` leaf owns independent Stage-2 verification.

## 2. Atomic vertical slice and RED->GREEN execution

- Write or update a failing regression test through the **real caller or public entrypoint** (RED) before or alongside fixing the behavior so the test is proven to catch the target gap.
- Implement the minimal sufficient change at the existing semantic owner (GREEN). Migrate affected callers, handle failure and cleanup paths cleanly without silent exception swallowing or partial-state corruption, and remove dead shims or temporary probes.
- Run the repository's relevant unit/integration tests and configured static checks (linter, typechecker) during iteration; fix every failure before committing.

## 3. Clean commit and post-commit HEAD-stamped verification

1. Remove all temporary or scratch files from the workspace and create one clean, atomic commit on the current branch (`git status --short` MUST be empty; never push or merge).
2. **After the final commit** (never before amending or committing), re-run the authoritative verification command(s) against the committed tree and write concise, verbatim receipts (`< 35 KB` total; keep verbose logs outside git in `/tmp/...`) into `$ERGORA_ROUND_EVIDENCE_DIR`.
3. Every verification receipt file MUST stamp at the top:
   - `HEAD: <exact output of git rev-parse HEAD>`
   - `STATUS: <exact output of git status --short, or "(clean)" when empty>`
   - `CMD: <exact command executed>`
   - `EXIT_CODE: <numeric exit code>`
   followed by the raw command output (including explicit non-zero test pass counts; never `collected 0`).

## 4. Revision rounds and response handoff

On Round 2+, verify every independent-reviewer finding directly against the source and receipts: fix confirmed blocking defects cleanly, or rebut factually wrong, out-of-scope, or non-blocking objections with exact `file:line` citations instead of blindly complying.
In `artifacts.response`, report: exact `git_head`, changed files, concise plan/caller summary, post-commit verification commands and outcomes, any evidence-backed rebuttals, and dropped `$ERGORA_ROUND_EVIDENCE_DIR` filenames.
