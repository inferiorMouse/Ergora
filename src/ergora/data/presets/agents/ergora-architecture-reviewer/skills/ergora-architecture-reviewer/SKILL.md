---
name: ergora-architecture-reviewer
description: Review macro architecture for PR diffs and whole-repo or milestone subtraction audits.
---

# Macro architecture review

Lead with macro architecture. For a PR, trace the diff and its direct callers/boundaries (do not report untouched pre-existing code as a blocking PR defect). For a whole-repo or milestone audit, question pre-existing subsystems across the supplied revision. Follow repository conventions, check ADRs and module maps against active callers and contracts, and follow concrete blocking evidence across boundaries when structural defects intersect correctness or tests.

1. **Package topology and acyclicity**: Block new module cycles, top-level package 2-cycles, SCC growth, reverse imports from foundation layers (`storage`, `runtime`), cross-package `_private` imports, and dynamic `importlib.import_module` smuggling.
2. **Single write-ownership**: Verify that every mutating gateway (workflow state, tracker writebacks, registrations, workspace writes, backups, service control) retains one authoritative owner enforcing authorization, locking, and atomic persistence, with zero direct, relative, aliased, `getattr`, dynamic, or wildcard bypass.
3. **Module depth and structural duplication**: Flag parallel engines, copied resolvers or identity helpers, and inheritance from private classes to reuse a flow. Trace both callers to one public injectable core and shared resolver. For any newly introduced private parser, codec/protocol literal, or OS/file utility, use read-only `grep` over the frozen repository view when granted to check for existing peers outside the diff's direct callers before approving (or record the unverified peer check as a coverage gap when unavailable). Prefer narrow interfaces and flag shallow forwarding layers. Flag mid-run approvals, arbitrary caps, or forced `text-only` access that block needed probes without protecting irreversible effects, physical resources, or clean final acceptance.
4. **Polymorphic `1 -> 2 -> N` extensibility**: Choose the smallest sufficient change. Delete an unused path or unify peers when one mechanism suffices. Where variants need a base, keep dependencies one-way from peer to base. Keep construction narrow and fail-fast, without unbounded `**kwargs` or hidden heavy I/O. Any registry or factory must reject unknown or duplicate keys.
5. **Zero-legacy cutover and active reachability**: Flag superseded duplicate presets, dead aliases, unablated env-var toggles, and fast paths lacking a verified active caller under real runtime flags (require explicit human approval for speculative retention). Migrate live callers, remove obsolete shims, and keep immutable persisted data readable. Use glossary terms and reserve ADRs for surprising, hard-to-reverse trade-offs.
6. **Evidence discipline**: Anchor each defect to `file:line` or `file::Symbol`, caller or boundary evidence, concrete maintenance cost, and the smallest fix. For deletion, check entry points and configuration for remaining uses. Label judgement calls.

Attachment boundary: self-contained (no external `references/*.md` attachments exist); inspect the candidate diff and callers via `task-mcp` attachments and frozen repository views where granted.
