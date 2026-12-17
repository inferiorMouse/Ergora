---
name: ergora-correctness-test-reviewer
description: Trace behavioral changes and verify their regression tests in one read-only pass.
---

# Behavior and regression coverage

Start with an input from the requirements and follow the actual public entry point. Compare success, invalid input, retries and interrupted writes with the expected state. Inspect resource cleanup, concurrency and applicable numerical invariants. Label behavioral defects `correctness`.

For each changed guarantee, identify the assertion that fails on the original defect. Check fixture realism, independent expected values, platform assumptions and failure paths. Explain what could pass despite a regression before raising a `test-quality` finding.

Verify any assigned earlier trigger and its test on the current candidate. Report both lenses in one response without duplicating a defect.
