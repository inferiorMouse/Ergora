# 7. Dependencies and Simplicity

English · [简体中文](../zh-CN/chronicles/07-dependency-decisions.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*Deleting 23,676 Lines Without Losing State*

A connection opened yesterday was a better test of our cleanup than a fresh install. The old process had already checked the database version. If we changed the version number and dropped a few tables, what would stop that process writing to the ones left behind?

## First we had to allow ourselves to add dependencies

On 17 December 2026, `2c2f083e` removed a check that locked the core to exactly two dependencies. It had been cheap to count packages. We had never charged the same account for maintaining our own HTML handling.

On 20 December, `5718bea8` and `a78717f2` changed three decisions. Each started with a different failure we wanted to avoid.

- **Rendering a report.** An author could hide content in markup. We use `nh3` to sanitize a narrow fragment. The host checks the original and decoded text, rejects unsupported markup and supplies the document shell and content security policy. Silently stripping part of a report could change the evidence a reader sees.
- **Reading a technical page.** A parser that flattens indentation can change the meaning of a diff. JustHTML lets us drop hidden elements and preserve indentation and block boundaries. We use `sanitize=False` for text extraction. That output has no authority to become trusted HTML.
- **Finding a declaration.** On Linux, `sg` can point to `newgrp`, a group-switching utility. We look for `ast-grep` by its full name and pass authorized bytes on standard input with project configuration disabled. Python retains its AST. Without the optional tool, a bounded lexical outline can miss declarations.

## What we kept writing ourselves

On a Linux 5.15 host where Bubblewrap failed to set up mounts, Landlock supported a [narrow read-only task](06-recovery-and-isolation.md). We still needed pre-execution controls and evidence that the process had been reaped. A launcher with no way to establish those facts would leave the hardest part with us.

Even a diff had a surprisingly specific contract. Put bare carriage returns between three changed Python statements. Git can see one line where Python sees three. Our [bounded Myers comparison](../../src/ergora/review/hygiene.py) normalizes physical lines and identifies all three. If the edit exceeds its bound we report analysis unavailable. An empty result would tell the reviewer something false.

## The deletion that could refuse to run

Across `d62c32c0` and `a788c513` we retired Temporal and seven other areas of dead machinery. Online verification, local service management and the legacy registration importer went first. Document proposals, unused integrations and adapters, remote memory mirroring and the generated symbol index followed. Local memory, shared cases, registered checks and original-operation recovery stayed.

Comparing `98ad2232` directly with `a788c513` gives 24,873 deletions and 1,197 additions across 260 files. The **net reduction of 23,676 tracked lines** includes tests and documentation. Production Python accounted for **8,987** of them.

For the SQLite v2 → v3 migration, we took a checked backup under the schema lock. Inside an immediate transaction we checked again for intervening changes. Even one row in either `kernel_runs` or `memory_mirrors` stops the migration before either table is dropped. Only after proving both empty could we remove them and replace the surviving writer checks.

| Recorded migration | Before | After |
|---|---:|---:|
| Writer identity | ERG2 | ERG3 |
| Tables | 25 | 23 |
| Writer triggers | 75 | 69 |
| Surviving rows on a copy of the live database | 19,316 | 19,316 |

Each surviving table checks the connection's writer identity on insert, update and delete. Yesterday's open connection still supplied ERG2. Its attempted delete failed. The [migration tests](../../tests/test_state_migrations.py) also exercise populated retired tables, backup failure and rollback.

The 20 December qualification for `a788c513` recorded 7,130 passes, 12 skips, zero failures and 331 installed-wheel passes. Independent builds matched. Those figures belong to that release. Retiring tests changed the denominator, so pass counts alone cannot compare coverage.

The [storage contract](../design/storage-and-identity.md) is the durable part. The [dependency choices](../design/interfaces-governance-and-rsi.md) are revisable. If a maintained tool can reproduce the line numbers, launch evidence or stale-writer rejection, we should run those same counterexamples against it before deciding to keep our code.

[Next · 8. Learning from Successful Runs](08-non-error-improvement.md)
