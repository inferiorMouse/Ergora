# 1. From Orchestration to Trust

English · [简体中文](../zh-CN/chronicles/01-trusted-core.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*367 Commits in Twenty Days*

On 20 December 2026 we deleted the machinery that used to tell us a campaign was complete. We still had to answer a more awkward question. If a training job was already running when the client died, what exactly had we authorized, and how could we find it without submitting it again?

To understand how that question came to define Ergora, start with the history the commit graph leaves out.

## The first commit was already a large system

[ADR 0001](../architecture/decisions/0001-refactoring-foundations.md) dates to 1 November 2026. By 8 November we had decisions about agent composition and nested workflows. By 30 November we were already worried about the size of the harness. The first public commit, `057e5be2` on 1 December, added **1,182 files and 229,778 lines**.

At `a788c513` on 20 December, Git could reach 367 commits, including 12 merges. Filtering out merges gives 355. Those twenty calendar days measure the public record. Treating them as the time it took to invent and build everything would erase the work that made the first commit possible.

## A replayable workflow could still end with an unsupported claim

Progress was easy to see in the graph. We could pick a backend for each leaf, limit a child's permissions and join the results. A campaign worker could replay its history. Yet at the end of a perfectly replayable sequence we might still have only the writer's word that a patch was faster.

On 15 December, `bc378248` put Autopilot runs and events in SQLite with a write-ahead log. The same day, `462791a4` added recovery by operation key for detached jobs. The distinction matters after a provider accepts a job and before the host gets a handle. Replaying the instruction to submit can spend the budget twice. Recovering the original operation lets us ask the provider what happened.

A different failure called for a different treatment of history. During debugging, the failed probe is often the best clue for the next edit. During blind review, the author's account of why the edit must work can bias the judge. [ADR 0011](../architecture/decisions/0011-two-mode-coordination-and-harness-principles.md), dated 17 December, gave those activities different views of the same work. On 18 December, `d088417e` tied promotion to verified measurements and blind review. Keeping a writer's working memory no longer implied giving that writer the last word.

## What we gave up

For a single operator, running another service to recover the control plane had become a recovery problem of its own. On 20 December, `d62c32c0` retired [Temporal campaigns](../architecture/decisions/0010-durable-campaign-orchestration-and-task-acceptance.md), online verification and local service management. At `a788c513` we also retired remote memory mirroring. We gave up distributed scheduling here. The local database needs reliable locking, and the operator still has to trust the host.

The graph kernel and loop survived. So did registered checks on exact candidates, offline handoff, session continuation and the original meaning of old receipts. Formal development still separates inventory, plan, work, integration, verification and review. Removing the campaign worker conferred no new right to accept a change.

That is where we drew the [local verification boundary](../design/authority-evidence-and-handoff.md). A stronger agent might need fewer handoffs. We can retest that on the same workload by counting reviewed deliveries and missed defects. Even a perfect planner needs an independent judge. A recorded intent alone cannot distinguish a lost reply from an unissued request. We need the original key to ask the provider, and the answer can still be unknown.

[Next · 2. When Rules Accumulated](02-rule-accumulation.md)
