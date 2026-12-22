# Ergora documentation

English · [简体中文](README.zh-CN.md) · [Project README](../README.md)

**[Verify your first workflow input](getting-started.md)** in a disposable Git project. Freeze the bundled `evidence-report` workflow, prepare synthetic source for `root/author` and check admission offline. Generating the actual report requires an authenticated backend.

## Getting started

[Install on Linux or WSL2](install/linux.md) · [Install on Windows](install/windows.md) · [Configure agents](agents/configuration.md) · [Register a project](projects/registration.md)

## Core concepts

- [Projects and workspaces](concepts/projects-and-workspaces.md) explains where code, state and execution records live.
- [Agents and resources](concepts/agents-and-resources.md) and [compositions and manifests](concepts/compositions-and-manifests.md) explain what a workflow freezes.
- [Permissions and grants](concepts/permissions-and-grants.md) and [proposals, execution and gates](concepts/proposals-execution-and-gates.md) distinguish a proposal from permission to run it.
- [Goal Mode and recovery](concepts/goal-mode-and-recovery.md) explains what stays fixed after interruption.

## Task guides

[Choose a workflow](operations/best-practices.md) or go straight to the step you need.

| Goal | Where to start | What to check next |
|---|---|---|
| Review a change | [Pin the material](review/materials.md) | [Invoke reviewers and aggregate results](review/invoke-and-aggregate.md) · [Training review](review/training.md) |
| Explain original evidence | [Write a report](review/evidence-reports.md) | [Read the receipts](reference/contracts.md) |
| Optimize training | [Choose a specialist](training/specialists.md) | [Hand off a proposal](training/proposals.md) · [Bound rounds and Jobs](training/controllers.md) |
| Verify a candidate | [Run a registered check](development/run-and-recover.md) | [Verify a handoff offline](development/evidence-and-export.md) |
| Read tracker sources | [Bind tracker & `ops github`](projects/issues.md) | [Collect PR/MR review material](review/materials.md) |
| Build a workflow | [Define agents](definitions/agents.md) · [Manage resources](definitions/resources.md) | [Compose and freeze](definitions/workflows/compose.md) · [Invoke a leaf](definitions/workflows/leaf-calls.md) |
| Change a definition | [Check ports and routing](definitions/workflows/contracts.md) | [Review grants](definitions/workflows/permissions.md) · [Publish a revision](definitions/workflows/revisions.md) |
| Learn from completed runs | [Choose an improvement](improvement/workflow.md) | [Replay a hypothesis](improvement/retrospectives.md) · [Evaluate a Skill](improvement/skills-and-evaluation.md) |
| Retain useful knowledge | [Record project memory](improvement/memory.md) | [Review source changes](improvement/research.md) |

## Operations

[Control and recover Autopilot runs](operations/autopilot.md) · [Use the console](operations/console.md) · [Use the terminal](operations/tui-and-themes.md) · [Back up and restore](operations/backup-recovery.md) · [Upgrade](install/upgrades.md) · [Troubleshoot](reference/troubleshooting.md)

## Reference

Check [CLI commands](reference/cli.md), [contracts and receipts](reference/contracts.md), [agent backends](agents/backends.md) or the [glossary](GLOSSARY.md). Designing your own coding-agent setup? See [Agent environment and Skill hygiene](operations/agent-environment-reference.md) for an optional design with a one-shot capability probe and portable Skill examples.

## Design and philosophy

Read the [design overview](design/overview.md) for the reasoning behind [storage](design/storage-and-identity.md), [composition](design/composition-and-definitions.md), [coordination and parallelism](design/coordination-and-parallelism.md), [execution](design/execution-and-data-plane.md), [evidence](design/authority-evidence-and-handoff.md) and [governance](design/interfaces-governance-and-rsi.md).

## Engineering Chronicles

[From Orchestration to Trust](chronicles/01-trusted-core.md) opens eight field reports on the experiments, failures and reversals behind these decisions.

## Architecture and decisions

Trace a run in the [framework tour](architecture/framework-tour.md), then find its [owner](architecture/module-map.md), [interfaces](architecture/interfaces.md) and [change protocol](architecture/component-change-protocols.md). Check the [current architecture](architecture/current.md) and [implementation plan](PLAN.md) when reading [historical decisions](architecture/decisions/).

[Formats](architecture/contracts/formats.md) · [Identities](architecture/contracts/identities.md) · [State migration](architecture/state-migrations.md) · [Testing](architecture/testing.md) · [Working agreements](../AGENTS.md) · [Third-party notices](../THIRD_PARTY_NOTICES.md)
