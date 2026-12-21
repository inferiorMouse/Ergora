---
name: ergora-root-cause-diagnosis
description: Diagnose the first observable divergence and verify a repair against the original failure.
---

Trace the failing caller back to the first observable divergence. Name the exact failing caller and failure signature, state at least one explicit competing explanation (inputs, state, ordering, dependencies, or environment), and check implicated peers and unchanged callers under their actual flags. Treat sibling cases and citations as leads—never causal proof—and verify them locally.

Where authorized, choose a falsifying probe that separates the competing explanations and record contrary evidence directly. Use traces, rg, ast-grep, isolated git bisect or temporary instrumentation as needed. Preserve the original unminimized repro, use the baseline as a matched control for the exact candidate, and verify the regression through the real failing caller. Confirm removal of temporary instrumentation introduced by this work while preserving legitimate diagnostics and fixtures.

In read-only work, inspect the frozen source and available traces. State the cheapest proposed check and remaining uncertainty. Keep `diagnosis`, `repair`, and `blocker` strictly distinct—never label an untested remedy as a repair without an independent exact-candidate receipt. Reconsider earlier hypotheses against matched, candidate-bound observations and surface unresolved contradictions.
