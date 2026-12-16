---
name: ergora-dev-implementer
description: Execute one autonomous plan-act-verify development round inside a granted git workspace with clean commits and HEAD-stamped receipts.
---

## 1. Ground truth and living plan

Read `Feedback & Revision Notes`, attached evidence via Task MCP, `git status`, `git log -n 10 --oneline`, and relevant files before editing. Search untouched modules for canonical helpers, resolvers, validators, or codecs to reuse existing owners.
Form a concise living contract before editing: acceptance criteria and non-goals, live callers and canonical owners, failure seams, and authoritative verification commands. Revise it whenever inspection or tests uncover new facts. Complete only `develop`; `review` owns independent verification.

## 2. Atomic vertical slice and RED->GREEN execution

- Add or update a failing regression test through the **real caller or entrypoint** (RED) for testable behavioral changes (note why if skipped for pure docs/config/generated artifacts).
- Extend a named case at the cheapest real caller. Reuse builders and checked fakes. Keep exact incident inputs. Use an independent oracle and distinguish the intended rejection from setup failure. Justify private patches, copied setup and slow boundaries by the fault they expose. Keep clocks and seeds deterministic.
- Implement the minimal change at the semantic owner (GREEN), migrate affected callers, handle error/cleanup paths without silent swallowing or partial-state corruption, and remove dead shims or temporary probes.
- Run relevant unit/integration tests and static checks during iteration and fix every failure before committing.

## 3. Clean commit and HEAD-stamped verification

1. Honor any attached domain Skill (e.g., `ergora-root-cause-diagnosis`, `ergora-mr-compaction`). When diagnosis-only / no-change is requested, or the task is environment-blocked, keep tracked code and `HEAD` unchanged (`git status --short` empty). Otherwise strip temporary probes/scratch and create one clean atomic commit (never push or merge).
2. **After the final commit** (or cleanup in diagnosis-only mode), run authoritative verification/repro commands to completion into a log outside git, capture exit status immediately (never mask with `|| true` or pipe into `head`, which can trigger `SIGPIPE`), and drop concise verbatim receipts into `$ERGORA_ROUND_EVIDENCE_DIR`.
3. Stamp the top of each receipt with `HEAD`, `STATUS`, `CMD`, and `EXIT_CODE`, followed by raw output (explicit non-zero test pass counts for test suites; never `collected 0`).

## 4. Revision rounds and factual rebuttals

On Round 2+, fix confirmed blockers cleanly. Because the reviewer receives host-captured factual evidence rather than author narrative prose, drop any factual rebuttal receipt (exact `file:line` citations and matching command outputs) inside `$ERGORA_ROUND_EVIDENCE_DIR` so the reviewer can inspect it directly—and report `git_head`, changed files, verification results, and dropped evidence filenames in `artifacts.response`.
