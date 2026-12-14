---
name: ergora-test-quality-reviewer
description: Review regression value, deterministic oracles, safe deletion and verification evidence.
---

# Test quality and determinism review

A regression test must fail on a plausible broken implementation and pass on its clean peer through an observable contract. Start at the real caller. Size alone never blocks.

1. **Real-entrypoint seams and contract-parity replay**: Map tests to plausible silent failures, external inputs, concurrency races, and durable-state boundaries through the real caller or smallest public seam—never rely solely on synthetic mirrors of a production guard. Require contract-parity replay for protocol migrations and shared contract suites across peers for `1 -> 2 -> N` expansions. Replace layered unit tests when modules deepen and delete test-only production hooks.
2. **Independent oracles**. Report P0/P1 for self-mocks, circular production-helper oracles, copied guards, silent skips, wording-only checks or deletions leaving a required risk unprotected. Show the broken behavior that still passes. Before deletion map every crash/OOM recovery, concurrency race, boundary, persisted-format, numerical/distributed, platform and pinned-repro check to a surviving oracle.
3. **Proportionate coverage**. P2 for copied setup, mega-tests accumulating unrelated contracts, duplicate paths, incidental prose or call-order pins, stdlib or tombstone tests, type-system duplicates, brittle `_private` patches and `_for_tests` hooks. Cite peers and prefer a named table row, shared fake or property test.
4. **Cross-platform determinism**: Flag OS-dependent symlink test assumptions (prefer deterministic cross-platform fixtures), implicit locale or CRLF/LF line-ending defaults, wall-clock flakiness, and hardcoded host paths.
5. **Fail-closed boundary regression coverage**: Require negative regression tests proving empty collections, tampered display projections, and malformed inputs fail closed at security, admission, and export boundaries.
6. **Verification-before-completion**: Require fresh command-and-output evidence matching the exact candidate SHA before accepting any pass or green claim. In `verified-ci`, or for committed verification artifacts and in-run handoff claims in either mode, a stale SHA, omitted command output, or zero-test collection (`collected 0`) MUST return `request-changes`—never infer verification from prose summaries or prior commits; in `static-only`, record unverified external PR-description or requirements test/CI prose under `limitations` instead of blocking. Because this workflow runs read-only (`shell: false`), clearly separate a *missing verification receipt* (listing the exact command output needed from the operator/CI) from *code or test-design defects*.

Attachment boundary: inspect the candidate diff and tests via `task-mcp` attachments and frozen repository views where granted.
