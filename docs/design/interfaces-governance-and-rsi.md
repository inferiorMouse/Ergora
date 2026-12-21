# 7. Interfaces, zero-sunk-cost governance and non-error RSI

English · [简体中文](../zh-CN/design/interfaces-governance-and-rsi.md) · [Documentation](../README.md) · [Design overview](overview.md)

A successful run can still be expensive to repeat. Suppose an agent opens dozens of files to find a definition, then writes a parser for a format the host already understands. An error log may be empty. The useful questions are what the agent could discover, which steps added value and whether a simpler workflow would succeed on unseen cases.

## Design for the next tool call

[SWE-agent's agent-computer interface](https://arxiv.org/abs/2405.15793) (2024, software benchmarks) and Anthropic's [Writing tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents) (2025, tool design and evaluation) motivate a practical test. Can the caller choose an operation, understand its output and recover from a mistake within its remaining budget?

The CLI groups commands by intent and shows detailed preset Skill listings on request. `ergora run` starts, inspects and controls runs, `ergora review` prepares and inspects review material, `ergora workflow` manages definitions, `ergora workflow plumbing` exposes lower-level composition operations and `ergora exp` investigates experience. [Help tests](../../tests/test_cli_hygiene.py) check discoverability at the parser and pipe boundaries. The [CLI reference](../reference/cli.md) owns the command details.

With Task MCP, a reviewer can use `outline` to locate a declaration, `grep` to find callers and `read` to inspect bounded ranges. An oversized outline can direct the caller to narrower searches. These tools work within the admitted view. After a model or client upgrade, compare task success, time to useful evidence, failed calls and bytes read on the same tasks. Shorter output can also omit the clue that mattered.

## Which code earns its maintenance cost?

Zero-sunk-cost governance asks what would break if an implementation disappeared today. Replace commodity code when a maintained library meets the actual constraints. Keep the smallest local mechanism that protects an invariant the alternative misses.

| Decision | Responsibility retained by Ergora |
|---|---|
| [`nh3` for report fragments](../../src/ergora/definitions/evidence_report.py) | The host checks audience and allowed markup and owns the outer document and content security policy. |
| [JustHTML for research](../../src/ergora/improvement/research.py) | Extract visible text, filter hidden nodes and preserve technical indentation. Extraction with `sanitize=False` gives no permission to render untrusted HTML. |
| [Optional `ast-grep` for outlines](../../src/ergora/agents/mcp/resources.py) | Feed permitted bytes over standard input, ignore project configuration and bound the result. Python uses its AST. A lexical fallback can miss structure. |
| [Custom Landlock launcher](execution-and-data-plane.md) | Bind pre-execution isolation to the actual profile and collect launch and reaping acknowledgments. |
| [Bounded Myers diff](../../src/ergora/review/hygiene.py) | Align changed lines with Python's physical line numbering, including bare carriage returns. Exceeding the edit bound reports unavailable analysis. |
| [`ERG3` writer fences](storage-and-identity.md) | Reject an obsolete connection even when it was open before migration. |

[Package boundaries](../architecture/module-map.md) make replacements local. Static tests check cycles at module, directory and package levels and restrict callers of sensitive writes such as backup restoration. The foundation packages `storage` and `runtime` have no outgoing imports to other Ergora packages. Static checks cannot authorize a live write.

Stage B illustrates atomic retirement. Remove obsolete entry points, implementations, packaging, tests and instructions together. Retiring Temporal left registered candidate checks and original operation recovery intact. Retiring remote memory mirroring left local memory intact and required a migration that refuses populated retired tables. Treat a surviving record as an obligation even when its old interface has gone.

## Learn from successful runs too

Non-error recursive self-improvement (RSI) starts with [read-only observations](../../src/ergora/operations/rsi_observability.py). `ergora exp telemetry` groups by workflow and scale. Completion includes pending runs in its denominator. Wall-time percentiles use available samples, including completed execution spans for `awaiting_acceptance` runs. Input token totals normalize across providers via `cache_included_in_input` (`input_tokens` / `total_input_tokens`, `uncached_input_tokens`, `cached_input_tokens`, `cache_write_tokens`). `ergora exp audit` surfaces tool error bursts, denials across run statuses, grants without observed use, incomplete receipts and provider-dependent `compaction_events` (Pi emits `compaction_end` and Claude Code emits `system/compact_boundary`, whereas `codex exec --json` v0.177.3 emits no JSON compaction event, so `0` on Codex means unobserved rather than guaranteed zero compactions). `ergora exp trajectories` follows individual runs, including successes. All three return `execution_authorized: false`.

These six questions help an investigator test hypotheses about a trajectory. The reports leave diagnosis to the reader.

| Look for | What to check in the original evidence |
|---|---|
| Context loss | Did a growing prompt obscure a constraint that was available early? |
| Missed tools | Did the actor rebuild a capability it could have discovered and used? |
| Coordination waste | Did repeated handoffs or patch stacking change the decision? |
| Metric gaming or escalating debate | Did work move outside the scoring window? What evidence could settle the dispute? |
| Verification gaps | Did the passing check reach the hardware or consumer that can fail? |
| Operator and quota burden | Which pauses required judgment, and which repeated the same recovery? |

A grant with no observed use may belong to an undispatched branch or a missing receipt. Check dispatch and instrumentation before proposing removal. [Observation tests](../../tests/test_rsi_observability.py)

## Keep four denominators separate

The [evaluation ledger](../../src/ergora/improvement/eval_ledger.py) fixes a schedule before outcomes are known. Independent adjudication supplies labels. The [metrics](../../src/ergora/improvement/eval_metrics.py) keep four populations distinct. An empty denominator yields no rate. Even when the telemetry window contains only one member of a cohort, its linked evaluation covers the full schedule or reports incomplete evidence.

| Measure | Numerator | Denominator |
|---|---|---|
| D1 · Fault approval | Completed approvals of faulty cases | All labeled faulty cases outside production approval audits, including undecided cases |
| D2 · Audited escape | Audited approvals found faulty | Sampled production approvals resolved as clean or faulty |
| D3 · Clean false block | Requests for changes or fabricated allegations on retained controls | Scheduled clean twins excluding faulty or invalidated controls |
| D4 · Operational completion | Completed slots without violations | All scheduled slots, including failed launches and blocked work |

D1 asks how often a fault gets through. D2 starts from what got through. For example, one escape in eight resolved audits with two unresolved gives an observed 1/8 and unweighted bounds from 1/10 to 3/10. The unresolved cases could go either way. D3 reports unresolved controls separately. D4 keeps a system that rarely finishes from looking reliable on its few successes. [Ledger tests](../../tests/test_eval_ledger.py)

## Test the counterfactual before adoption

A successful trace suggests a hypothesis. [Retrospective replay](../improvement/retrospectives.md) can compare a proposed edit against the incumbent on pinned cases. For `template-forge`, a detached check binds the actual product and dependencies. The [host comparison](../../src/ergora/improvement/template_forge_eval.py) can compare incumbent, simplified and proposed arms under frozen cases, grants, grader and budget. Keep hidden controls outside the author's reach. A cheaper broken arm cannot win on cost alone.

The independent auditor checks the winning product and sealed comparison for the exact attempt. Without a trusted provider or matching archive the workflow stops at `host_check_required`. An approving paragraph cannot substitute for that evidence. [Forge and its host check](../operations/autopilot.md) describe the integration. Human adoption remains separate. Existing runs keep their frozen inputs.
