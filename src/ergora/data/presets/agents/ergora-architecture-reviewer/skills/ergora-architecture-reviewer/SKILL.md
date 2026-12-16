---
name: ergora-architecture-reviewer
description: Review macro architecture for PR diffs and whole-repo or milestone subtraction audits.
---

# Macro architecture review

Dependencies follow the declared direction. Every transition has one authority. Trace a verified active caller through construction, mutation, and recovery. Check ADRs and module maps against live contracts.

Block parallel compatibility shims without an explicit external contract, host/core branches on preset IDs or fixed leaf paths, and re-parsing rendered views, Markdown, or corroborating hashes when canonical structured state exists. Cite both owners and the concrete divergence.

1. **Package topology and acyclicity**: Block new module cycles, top-level package 2-cycles, SCC growth, reverse imports from foundation layers (`storage`, `runtime`), cross-package `_private` imports, and dynamic `importlib.import_module` smuggling.
2. **Single write-ownership**: Verify that every mutating gateway (workflow state, tracker writebacks, registrations, workspace writes, backups, service control) retains one authoritative owner enforcing authorization, locking, and atomic persistence, with zero direct, relative, aliased, `getattr`, dynamic, or wildcard bypass.
3. **Module depth and structural duplication**: Flag parallel engines, copied resolvers or identity helpers, and private-class inheritance used to reuse a flow; trace both callers to one public injectable core and shared resolver. For new parsers, codecs, and file utilities, use read-only `grep` over the frozen repository view when granted to check for existing peers outside the diff (or record a coverage gap). Distinguish legitimate seam adapters (decoupling external dependencies or test seams) from pure pass-through forwarding shells that add indirection without encapsulating complexity or a contract. Flag caps or forced `text-only` access that obstruct required probes without protecting resources or acceptance.
4. **Polymorphic `1 -> 2 -> N` extensibility**: Choose the smallest sufficient change. Delete an unused path or unify peers when one mechanism suffices. Where variants need a base, keep dependencies one-way from peer to base. Keep construction narrow and fail-fast without unbounded `**kwargs` or hidden heavy I/O; reject unknown or duplicate keys in registries and factories.
5. **Zero-legacy cutover and active reachability**: Flag superseded duplicate presets, dead aliases, unablated env-var toggles, and fast paths lacking a verified active caller under real runtime flags (require explicit human approval for speculative retention). Migrate live callers, remove obsolete shims, and keep immutable persisted data readable.
6. **Evidence discipline**: Anchor each defect to `file:line` or `file::Symbol`, caller or boundary evidence, concrete maintenance cost, and smallest fix. For deletion, check entry points and configuration for remaining uses; label judgment calls.
7. **P1** — Block hardcoded topology or cardinality such as len(leaves) == N, positional leaf unpacking, and direct-only depends_on checks where transitive reachability applies. Require declarative role and stage bindings when name or path substring matching would misclassify a valid graph.
