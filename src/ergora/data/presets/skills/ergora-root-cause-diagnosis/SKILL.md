---
name: ergora-root-cause-diagnosis
description: Diagnose and fix reproducible failures via RED repro, competing-hypothesis falsification, and verified upstream remedies.
---
## Repro


Record the failing caller, candidate, input and first observable divergence. Before editing production code, inspect read-only, query original traces or receipts, and build a fast deterministic RED repro asserting the exact symptom (minimize load-bearing steps; amplify flakes via loop/seed/concurrency; keep the un-minimized command). If environment-blocked, stop cleanly without guessing and report tried commands plus missing capability.

Separate observations from explanations; if `text-only` hides decisive evidence, name the gap and keep the cause provisional. When ambiguity exists, compare competing causes across distinct layers (upstream state, aliasing, keying, ordering, caller) with divergent predictions. Run the cheapest discriminating probe (`git bisect`, trace, or temporary `[DEBUG-<tag>]` logs) with a matched control, cite raw output, and discard contradicted causes until the survivor predicts both failure and control. Before touching a downstream validator or error site, verify upstream callers are not sending invalid state—never mask upstream bugs by relaxing downstream checks.

Start with one investigator; add a challenger only when surviving causes imply different fixes. Confirming a cause earns no credit for an untested remedy: in read-only or diagnosis-only runs, leave tracked code unchanged, preserve failed attempts, and label remedies unverified with their falsifying probe (if unresolved, name the next decisive observation). In fix-and-verify runs, add a real-seam RED test first, fix the upstream owner, confirm GREEN plus un-minimized repro, strip all `[DEBUG-...]` probes/temp files, and verify GREEN post-commit. Reviewers must verify pre-fix RED or environment-block proof, upstream falsification (no downstream symptom patch), un-minimized repro when fixing, and `mcp_ergora_task_grep` clean of `[DEBUG-`.
