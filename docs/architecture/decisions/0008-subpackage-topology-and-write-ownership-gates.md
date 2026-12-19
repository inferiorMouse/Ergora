# ADR 0008: Subpackage Topology, Package-Cycle Ratchet, and Authoritative Write-Ownership Gates

English · [简体中文](../../zh-CN/architecture/decisions/0008-subpackage-topology-and-write-ownership-gates.md) · [Documentation](../../README.md)

- **Status**: Accepted (Supersedes [ADR 0002](https://github.com/inferiorMouse/Ergora/blob/c973f70a50f32ee579242a8a2d60895df9aad2e1/docs/architecture/decisions/0002-static-boundaries.md))
- **Date**: 2026-12-01

## Context

After Ergora evolved from 27 flat modules ([ADR 0002](https://github.com/inferiorMouse/Ergora/blob/c973f70a50f32ee579242a8a2d60895df9aad2e1/docs/architecture/decisions/0002-static-boundaries.md)) into 140 first-party modules across 13 responsibility subpackages (`agents`, `campaigns`, `configuration`, `definitions`, `development`, `improvement`, `interfaces`, `issues`, `native`, `operations`, `runtime`, `storage`, `training`), file-level acyclicity alone did not stop packages from entangling into a 10-package Strongly Connected Component (SCC) or stop adapters from bypassing single-owner mutating gateways.

## Decision

1. **Preserve strict foundation & transport layers**:
   - `storage/` and `runtime/` remain acyclic foundations with zero outgoing dependencies on other Ergora packages; foundation modules listed in `tests/test_architecture_boundaries.py` remain stdlib-only.
   - `interfaces/` remains the top transport layer; no domain or application module may import `ergora.interfaces` or `ergora.__main__`.
   - First-party modules cannot import reference platform internals.
2. **Enforce monotonic package-cycle & SCC ratchets**:
   - `tests/test_repo_governance.py` computes the top-level package dependency graph and Tarjan SCCs, forbidding any new 2-cycle or 3+-cycle package entry and shrinking `ALLOWED_LEGACY_PACKAGE_CYCLE_PAIRS` (`15 → 10`) and `ALLOWED_LEGACY_SCC_PACKAGES` (`10 → 9`, liberating `native/`) as reverse edges are broken.
   - Dynamic `importlib.import_module` calls must never be used to smuggle reverse dependencies past static boundary checks.
3. **Guard single-owner authoritative write entrypoints via AST gates**:
   - `_AUTHORITATIVE_WRITE_GATES` in `tests/test_architecture_boundaries.py` restricts registration file publication, candidate check authorization and cancellation, issue writebacks and offline backups to their declared callers. It checks direct, relative, aliased, dynamic, `getattr` and wildcard access.

## Consequences

- Architectural drift fails fast in local and CI unit tests (~2s) without needing external graph linters.
- Removing a legacy package cycle locks the improvement permanently by pruning the ratchet tuple.
- Adding a new mutating external or workflow gateway requires declaring its single authorized caller in `_AUTHORITATIVE_WRITE_GATES`.

The counts and write gateways above describe the topology at decision time. [Current module map](../module-map.md)
