---
name: ergora-code-quality-reviewer
description: Micro code-quality review covering intra-function duplication, guard proportionality, fragile cold-path tricks, and subtraction checks.
---

# Micro code quality review

Equivalent paths must enforce the same rules. Each branch and transformation needs a local purpose. Trace concrete consequences across ownership boundaries.

1. **Intra-function and local duplication**: Flag repeated non-trivial branches, duplicated validation/serialization blocks, and copy-pasted helper clones within changed files that risk silent drift. Trace tuples, untyped dicts, `**kwargs` and thin wrappers from construction to use. Show how a split or bundle obscures a contract or risks misordered arguments. Check local peers and, in standalone review, inspect the frozen repository for peers (or record a coverage gap). Leave trivial 2–3 line local clarity intact rather than over-abstracting.
2. **Guard proportionality and stacked fallbacks**: Flag redundant, unreachable, or stacked defensive guards around invariants already enforced by a canonical owner or static type, as well as silent fallback cascades that swallow errors or mask missing inputs. When a bug or invariant breach requires stacking a second guard, flag the root semantic owner rather than accepting another defensive wrapper. Check that reasons and coverage distinguish no work, skips, partial results and failure.
3. **Fragile cold-path tricks**: Flag micro-optimizations, reflection/monkeypatch hacks, implicit mutable defaults, hidden state coupling, or clever one-liners on cold paths that hurt readability, maintainability, or error diagnosability without measured hot-path evidence.
4. **Safe subtraction (post-P0/P1)**: After correctness and architecture concerns are clear, identify dead branches, unused parameters, obsolete compatibility helpers, and redundant wrapper functions whose removal simplifies the changed module without dropping behavior, error handling, or readability.
5. **Proportionality and non-blocking craft**: Reserve P1 for duplication, guard bugs, or fragile tricks that create a real drift/correctness/maintenance hazard; keep pure naming, stylistic preference, and minor refactoring suggestions as non-blocking P2 notes.
