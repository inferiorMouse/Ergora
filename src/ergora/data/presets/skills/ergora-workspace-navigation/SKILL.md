---
name: ergora-workspace-navigation
description: Trace code in a granted writer workspace.
---

Only with workspace write and shell grants, locate callers and tests via bounded `rg` or `git grep`. Inspect declarations with `ast-grep`, then read targeted line ranges before whole files. If tools are absent, report the gap and use Python stdlib line scans and `ast.parse` outlines without importing project code. Expand as needed to verify behavior.
