# 1. First principles and positioning

English · [简体中文](../zh-CN/design/overview.md) · [Documentation](../README.md) · [Framework tour](../architecture/framework-tour.md)

A training change makes the timed steps faster. Did it reduce the work, or move it into warmup? If the submitter loses the reply, is a second run safe? Who can accept the change? Even a perfect description of the patch cannot answer those questions. They require comparable measurements, a record of the original submission and someone with authority to decide.

Ergora gives an individual engineer a local way to keep those facts together across coding agents, process restarts and remote Jobs. The design below describes `7d4ac6d5`, after the Stage B retirements completed at `a788c513`. It assumes a trusted operator and host. A compromised host can falsify its own records.

## What the host must own

- **Identity before execution.** A preview expands exact definitions under a grant. Freezing fixes the manifest and its digest. Admission checks the actual leaf and route. A model name in a configuration file says little about installed tools, credentials, live capacity or task success.
- **Independent judgment where incentives diverge.** A writer can explore in one workspace. For a promotion decision the host binds the candidate, workload, trusted checks and independent review. A reviewer can challenge a measurement. Only an authorized producer can supply one.
- **Continuity across interruption.** The host commits an attempt before sending an external request. If the reply disappears, the operator needs the original key, remaining budget and evidence of resource release. A fresh chat summary cannot reconstruct them.

These responsibilities form one trusted core. [ADR 0011](../architecture/decisions/0011-two-mode-coordination-and-harness-principles.md) gives it two coordination modes. In Mode A the host limits what each judge can see. In Mode B an actor keeps observations close to the next edit and hands a milestone back for independent assessment.

Formal development retains the six-stage contract of inventory, plan, work, integrate, verify and review. Plan approval, trusted integration and checks, and independent review stay with the original owners. The [task schema](../../src/ergora/data/schemas/task-definition.json) can identify a native six-stage instance. Freezing a standalone graph neither invokes that executor nor grants merge permission. See [current execution scope](../architecture/current.md).

## Where other tools fit

This December 2026 comparison is about which responsibilities an operator wants to take on. It makes no ranking of model quality or service reliability.

| Starting point | A good reason to choose it | The choice in Ergora |
|---|---|---|
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/overview) | Build an application around programmable graphs, checkpoints and interrupts. | Provide a ready-to-run CLI with fixed rules for grants, evidence and recovery. This trades application flexibility for a shared review contract. |
| [OpenHands](https://docs.openhands.dev/) | Run agents through a shared interface with managed or containerized execution environments. | Work from a local state directory with native Linux controls for supported isolation profiles. The operator owns host prerequisites. |
| [Claude Code](https://code.claude.com/docs/en/overview) | Pair interactively with a terminal agent using its native tools, permissions and hooks. | Use it as a backend, with the option to assign independent judgment to another family. |
| [Codex CLI](https://developers.openai.com/codex/cli/) | Iterate directly on a repository within one coding session. | Bind a qualified executor to a sprint and keep trial records outside its context. A small edit may need only the interactive client. |
| [SWE-agent](https://swe-agent.com/latest/) | Study the agent-computer interface on reproducible software tasks. | Apply the interface lessons to bounded evidence reads, then connect the result to the original candidate and Job. |
| [Temporal](https://docs.temporal.io/) | Coordinate distributed workers through durable event histories and replay. | Retire the service dependency for local control. SQLite and explicit reconciliation leave fleet orchestration outside the core. |

## What should change as models improve?

**Structural invariants** survive a model upgrade. Authorization comes from the grant. A lost network reply leaves an uncertain effect. A performance comparison needs the same work and verified quality. A model cannot expand a GPU's memory capacity or independently certify its own claim.

**Empirical choices** include how much context to send, how many reviewers to use and whether a different model family improves recall. For the 2025–2026 studies and runs below, keep the workload, budget and scoring rule fixed when retesting on a stronger model or a new client. Change the default if the measured trade-off changes.

## Follow a decision through the system

| Chapter | Design question |
|---|---|
| [2. Storage and identity](storage-and-identity.md) | What survives a crash between submission and acknowledgment? |
| [3. Composition and context](composition-and-definitions.md) | Which facts, Skills and permissions reach one leaf? |
| [4. Coordination and parallelism](coordination-and-parallelism.md) | When should peers share a premise and when should an actor keep working? |
| [5. Execution and isolation](execution-and-data-plane.md) | Which test reaches the actual failure boundary? |
| [6. Evidence and decisions](authority-evidence-and-handoff.md) | Who can advance a candidate or change an assumption? |
| [7. Interfaces and governance](interfaces-governance-and-rsi.md) | What evidence justifies adopting or retiring a tool? |
