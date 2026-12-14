---
name: ergora-dev-implementer
description: Execute one autonomous Stage-2 plan-act-verify round inside a granted git workspace with clean commits and HEAD-stamped receipts.
---

## 1. Ground truth and living plan

Read `Feedback & Revision Notes`, scoped operator evidence via `mcp_ergora_task_*`, `git status`, `git log -n 10 --oneline`, and relevant files BEFORE editing. Search untouched modules for canonical helpers, resolvers, validators, or codecs to reuse existing owners.
Form a concise living contract before mutating code: acceptance criteria & non-goals, live callers & canonical owners, risk/failure seams, and authoritative verification commands. Revise it immediately whenever inspection, probes, or tests uncover new facts. Complete only `develop`; `review` owns independent Stage-2 verification.

## 2. Atomic vertical slice and RED->GREEN execution

- Add or update a failing regression test through the **real caller or entrypoint** (RED) before or alongside fixing behavior.
- Prefer real boundary callers, independent oracles, shared fakes, and focused parameterized tables over copied setup, private mocks, or mega-test accretion.
- Implement the minimal change at the semantic owner (GREEN), migrate affected callers, handle error/cleanup paths without silent swallowing or partial-state corruption, and remove dead shims or temporary probes.
- Run relevant unit/integration tests and static checks during iteration and fix every failure before committing.

## 3. Clean commit (or diagnosis-only) and HEAD-stamped verification

1. Honor any attached domain Skill (e.g., `ergora-root-cause-diagnosis`). When the task explicitly requests diagnosis-only / no-change output (or is environment-blocked), keep tracked code and `HEAD` unchanged (`git status --short` empty) and skip committing. Otherwise remove all temporary probes/scratch files and create one clean atomic commit (`git status --short` empty; never push or merge).
2. **After the final commit** (or cleanup in diagnosis-only mode), run authoritative verification/repro commands to completion into a log file outside the repository, capture each command's exit status immediately (never mask failures with `|| true` or pipe verifiers into truncators like `cmd | head`, which can abort verbose runs with `SIGPIPE` even under `pipefail`), truncate only when displaying excerpts, and drop concise verbatim receipts (`< 35 KB` total) into `$ERGORA_ROUND_EVIDENCE_DIR`.
3. Stamp the top of each verification receipt with:
   - `HEAD: <exact output of git rev-parse HEAD>`
   - `STATUS: <exact output of git status --short, or "(clean)">`
   - `CMD: <exact command executed>`
   - `EXIT_CODE: <numeric exit code>`
   followed by raw output (explicit non-zero test pass counts; never `collected 0`).

## 4. Revision rounds and handoff

On Round 2+, check each reviewer finding against source and receipts: fix confirmed blockers cleanly, or rebut factually wrong/non-blocking objections with exact `file:line` citations.
In `artifacts.response`, report exact `git_head`, changed files, compact plan/root-cause summary, verification commands/results, any rebuttals, and dropped `$ERGORA_ROUND_EVIDENCE_DIR` filenames.
