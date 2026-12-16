---
name: ergora-root-cause-diagnosis
description: Upstream root-cause diagnosis with competing hypotheses, discriminating probes, and regression verification.
---

## Role boundaries

- **Read-only diagnostician (`shell: false`)**: Inspect frozen `repo/` and evidence via Task MCP (`list`/`read`/`grep`/`outline`). Separate verified observations from hypotheses, propose discriminating probes/repros, and state uncertainty—never attempt workspace edits or shell commands.
- **Authorized writer (`shell: true`)**: Run probes, `git bisect`, or temporary `[DEBUG-<tag>]` logs, prove pre-fix RED, fix the upstream owner, verify GREEN + original repro, and strip `[DEBUG-` probes before commit.

## Method

1. **Separate observations from hypotheses.** Ground the first divergence in `file:line` and raw receipt logs before naming a cause; separate proving a cause from an untested remedy and list unresolved gaps.
2. **Compare competing causes across layers.** List hypotheses across distinct layers (state, aliasing, keying, ordering, caller, environment/infra) with divergent predictions.
3. **Discriminating probe first.** Run the cheapest falsifying probe (`git bisect`, targeted trace, or `[DEBUG-<tag>]`) with a matched control; check environment/dependency blocks before editing code.
4. **Mandatory Sibling Sweep.** Before reporting a defect, do both checks. Run 1–2 bounded read-only `grep` checks for the exact defect signature or use `ast-grep` for structural matches. Enumerate every member of the affected peer family side by side and compare expected behavior to catch omissions and asymmetry that search misses. Include a **Sibling Sweep** note with exact queries, targets, peers, and hits or “0 siblings”. Fix coupled in-scope siblings when authorized and list verified out-of-scope file:line locations.
5. **Verify the upstream fix.** Verify pre-fix RED -> post-fix GREEN through the real caller and full repro. Strip `[DEBUG-` probes and keep tracked `HEAD` unchanged for diagnosis-only or verified environment-blocked runs.
