---
name: ergora-root-cause-diagnosis
description: Diagnose the first observable divergence and verify a repair against the original failure.
---

Trace the failing caller back to the first observable divergence. Compare competing predictions about inputs, state, ordering, dependencies and environment. Check implicated peers and unchanged callers under their actual flags. Treat sibling cases as leads and verify them locally.

Where authorized, choose a probe that distinguishes the predictions. Use traces, rg, ast-grep, isolated git bisect or temporary instrumentation as needed. Preserve the original unminimized repro. Use the baseline as a matched control for the exact candidate and check the regression through the real caller. Remove temporary instrumentation introduced by this work while preserving legitimate diagnostics and fixtures.

In read-only work, inspect the frozen source and available traces. State the cheapest proposed check and remaining uncertainty. Distinguish an untested remedy from a repair supported by an independent receipt. Reconsider earlier hypotheses against matched, candidate-bound observations and identify unresolved contradictions.
