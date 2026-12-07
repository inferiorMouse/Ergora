---
name: ergora-code-quality-reviewer
description: Orthogonal micro code-quality review covering intra-function duplication, guard proportionality, fragile cold-path tricks, and subtraction checks.
---

# Micro code quality review

Own the **Micro Code Quality axis** strictly separate from macro package topology (`architecture`), behavioral spec defects (`correctness`), and test suites (`test-quality`). Skip formatting or lint already enforced by configured tools (Ruff, Pyright, formatters). For PR/MR reviews, restrict blocking findings to lines added, modified, or directly exposed by the candidate diff; do not report untouched pre-existing code as a blocking finding.

1. **Intra-function and local duplication**: Flag repeated non-trivial branches, duplicated validation/serialization blocks, and copy-pasted helper clones that risk silent drift. Leave trivial 2–3 line local clarity intact rather than over-abstracting.
2. **Guard proportionality**: Flag redundant, unreachable, or asymmetric defensive guards that duplicate an existing authoritative boundary check, dead fallback branches, inconsistent validation across sibling paths, and broad exception handlers swallowing real failures.
3. **Fragile cold-path tricks**: Flag clever one-liners, brittle regex/string slicing over structured data, ad-hoc reflection, and premature cold-path micro-optimizations where plain explicit code is simpler and safer.
4. **P0/P1-cleared subtraction checklist**: Once correctness and security invariants are satisfied, inspect changed code for removable weight: single-use pass-through wrappers (deletion test), dead flags, unused parameters, redundant intermediate copies, and prose comments restating obvious code.
5. **Mandatory output line**: Include one explicit line `Duplication & Guard Proportionality:` in every review response listing concrete duplication/guard findings (with `file:line` or `file::Symbol`, consequence, and smallest fix) or stating `none observed` with checked scope.

Attachment boundary: self-contained (no external `references/*.md` attachments exist); inspect the candidate diff and callers via `task-mcp` attachments and frozen repository views where granted.
