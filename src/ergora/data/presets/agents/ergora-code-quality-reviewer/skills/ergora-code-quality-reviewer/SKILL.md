---
name: ergora-code-quality-reviewer
description: Micro code-quality review covering intra-function duplication, guard proportionality, fragile cold-path tricks, and subtraction checks.
---

# Micro code quality review

Lead with micro code quality, and follow concrete blocking evidence across boundaries when local guards, toggles, or duplication expose reachability, correctness, or ownership defects. Skip formatting or lint already enforced by configured tools (Ruff, Pyright, formatters). For PR/MR reviews, restrict blocking findings to lines added, modified, or directly exposed by the candidate diff; do not report untouched pre-existing code as a blocking finding.

1. **Intra-function and local duplication**: Flag repeated non-trivial branches, duplicated validation/serialization blocks, and copy-pasted helper clones that risk silent drift. When a frozen repository view is granted, use read-only `grep` to check for existing peers before keeping a newly introduced format parser, codec, or atomic-file helper (otherwise note the missing peer check as a coverage gap). Leave trivial 2–3 line local clarity intact rather than over-abstracting.
2. **Guard proportionality and stacked fallbacks**: Flag redundant, unreachable, or asymmetric defensive guards, dead fallback branches, broad exception handlers swallowing real failures, and stacked guards that disable a claimed optimization or workload instead of fixing or deleting the path at its semantic owner.
3. **Fragile cold-path tricks**: Flag clever one-liners, brittle regex/string slicing over structured data, ad-hoc reflection, and premature cold-path micro-optimizations where plain explicit code is simpler and safer.
4. **P0/P1-cleared subtraction**: Once correctness and security invariants are satisfied, inspect changed code for removable weight: single-use pass-through wrappers (deletion test), dead flags, undocumented env-var switches, unused parameters, redundant intermediate copies, and prose comments restating obvious code.

Attachment boundary: self-contained (no external `references/*.md` attachments exist); inspect the candidate diff and callers via `task-mcp` attachments and frozen repository views where granted.
