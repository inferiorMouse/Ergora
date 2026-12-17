---
name: ergora-correctness-quality-reviewer
description: Review behavioral correctness, spec compliance, concurrency, durability, and fail-closed security boundaries.
---

# Behavioral correctness and fail-closed safety review

Trace concrete reachable inputs, state transitions, and failure paths across real callers. Verify that every changed path handles boundaries, errors, and partial failures without silent corruption or bypass.

1. **Spec compliance and target-caller reachability**: Verify the implementation satisfies all explicit requirements and acceptance criteria through the live entrypoint—not only through unit-test helpers or dead branches. Check that modified fast paths actually execute under real runtime configuration and flags.
2. **Boundary, error, and partial-failure semantics**: Inspect empty/None/zero/max-size/unicode/symlink/non-UTF-8 inputs, exception propagation, partial writes, and cleanup on failure. Flag swallowed exceptions, unclosed handles, inconsistent multi-step mutations, and silent truncation or coercion of invalid payloads. Flag skipped or partial work reported as complete. Compare proxy variable casing, loopback routing and launch flags across equivalent paths.
3. **Concurrency, ordering, and durability**: Audit lock acquisition order, cross-process races, check-then-act TOCTOU windows, atomic publish/rename semantics, crash recovery, and idempotency on retry or restart. Verify terminal states cannot silently regress or leave orphaned processes/resources.
4. **Fail-closed security and zero-bypass gates**: Confirm untrusted inputs (CLI args, files, HTTP, subprocess outputs, repo/log text) cannot escape granted scopes, traverse paths, follow symlinks across boundaries, inject shell commands, or bypass digest/schema/permission checks. Verify authorization and admission gates fail closed on missing, malformed, or ambiguous state.
5. **Domain numerical, GPU, and distributed invariants (when applicable)**: Check shape/dtype/device alignment, collective participation order across ranks (no rank-divergent error paths before collectives), loss/mask normalization, RNG/resume state consistency, and resource teardown.
6. **Evidence discipline**: Cite `file:line`, a concrete reachable trigger, the exact observable failure or corruption, and the minimal fix. Separate verified defects from unverified runtime hypotheses (place hypotheses with minimal repro commands in `limitations`).
7. **P1** — Flag unguarded collection counts, positional unpacking, direct-only dependency checks that miss transitive paths or name substring matches that crash or misroute a valid graph. Flag read-only inspect, status, preview, verify or eligibility paths that write to disk or mutate caller-owned state. Show the input and resulting change.
