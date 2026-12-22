# Ergora

[![Portability CI](https://github.com/inferiorMouse/Ergora/actions/workflows/portability.yml/badge.svg)](https://github.com/inferiorMouse/Ergora/actions/workflows/portability.yml) [![Quality Gates](https://github.com/inferiorMouse/Ergora/actions/workflows/quality-gates.yml/badge.svg)](https://github.com/inferiorMouse/Ergora/actions/workflows/quality-gates.yml) [![Version 0.2.0](https://img.shields.io/badge/version-0.2.0-blue.svg)](pyproject.toml) [![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml) [![License Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green.svg)](LICENSE)

English · [简体中文](README.zh-CN.md)

**Multi-agent workflows for repository review, training proposals and candidate checks.**

Ergora connects project goals, roles, permitted changes, trusted checks and independent review to original execution evidence. Each project keeps its Git repository and optional read-only tracker binding.

The CLI, terminal cockpit (`ergora ui terminal`), and local web console (`ergora ui web`) manage definitions, workflow runs and their receipts. [Documentation](docs/README.md) · [Current implementation](docs/PLAN.md)

Choose from [nine bundled workflows](docs/definitions/workflows/compose.md#use-bundled-domain-compositions) or compose your own. Standalone graphs and checkpointed Autopilot runs share an execution engine. The [framework tour](docs/architecture/framework-tour.md) traces a run from frozen definitions to original receipts.

## Quick start

Follow [Verify your first workflow input](docs/getting-started.md) to freeze `evidence-report` and check a synthetic input offline. Generating a report is optional and requires an authenticated backend.

Use Git, Python 3.11+ and venv/pip on Linux. Clone the current source into a new directory.

```bash
git clone https://github.com/inferiorMouse/Ergora.git "$HOME/Ergora"
cd "$HOME/Ergora"
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"

ergora doctor
ergora workflow presets
ergora --help
```

To open the optional console, run `ergora ui web`. Read the login token from the file shown by `ergora ui web`, then sign in to the console. The packaged console needs no Node build or runtime CDN. Registered candidate checks require Linux/WSL2 and an explicitly trusted container. [Console sign-in](docs/operations/console.md#sign-in-to-the-local-console) · [Windows installation](docs/install/windows.md)

The `control` (default), `development` and `research` profiles install the web control plane. [Installation](docs/install/linux.md) covers profiles and offline wheels. Profiles do not authenticate Agents, start services or run training. Pin a complete Git commit when reproducing an acceptance record; the package version alone does not identify equivalent source.

## Choose a task

[Choose a workflow](docs/operations/best-practices.md) · [CLI reference](docs/reference/cli.md) · [Agent environment and Skill hygiene](docs/operations/agent-environment-reference.md)

|Goal|Start here|
|---|---|
|Define specialists or a nested workflow|[Agent definitions](docs/definitions/agents.md) and [workflow composition](docs/definitions/workflows/compose.md)|
|Collect and review exact PR/MR material|[Review material](docs/review/materials.md), then [explicit reviewers and aggregation](docs/review/invoke-and-aggregate.md)|
|Design and measure a training or inference optimization|[Specialist proposals](docs/training/proposals.md) · [Autopilot & presets](docs/operations/autopilot.md)|
|Operate a run from the terminal cockpit|[Interactive TUI & advisory cards](docs/operations/tui-and-themes.md) · [Read-only GitHub inspection](docs/projects/issues.md)|
|Run bounded rounds and check the metric target|[Workflow controllers](docs/training/controllers.md)|
|Write a report from original evidence|[Evidence reports](docs/review/evidence-reports.md)|
|Audit telemetry, trajectories, and retrospectives|[Improvement workflow](docs/improvement/workflow.md)|
|Move, upgrade, or recover the local task stack|[Joint backup and recovery](docs/operations/backup-recovery.md) · [Upgrades](docs/install/upgrades.md)|

Before running a graph, [configure and authenticate the selected backend](docs/agents/configuration.md), [register a committed business repository and trusted checks](docs/projects/registration.md), and freeze the selected workflow manifest. Native backend login and optional custom API-provider configuration follow their actual supported paths; Ergora does not log in or copy account state.

## Candidate checks and review

Use `ergora review` to prepare review material for exact commits. Use `ergora workflow plumbing candidate-check` to authorize a registered check against an existing export and read its Job receipt. Earlier development runs remain with the installation that owns them. [Candidate check procedure](docs/development/run-and-recover.md)

Definitions accumulate ancestor Skills and context while narrowing permissions down the structural parent chain. A valid definition or saved manifest does not execute a graph. The [workflow contracts](docs/definitions/workflows/contracts.md) and [permission rules](docs/definitions/workflows/permissions.md) explain supported projections and limits.

## Current scope

Use Ergora `0.2.0` for small trials on one machine with trusted projects. Linux and native Windows support the control plane; the [Windows guide](docs/install/windows.md) identifies execution boundaries. The fixed-check worker uses the current trusted container and Unix user, without per-Agent operating-system isolation.

In [bounded rounds](docs/training/controllers.md), the operator grants each benchmark tool and fixes the round limit and deadline. Evaluate performance against paired observations from the original Jobs and check workload quality before adopting a change.

Backend availability, supported modes, authentication, actual execution and business quality are separate facts. Unsupported operations fail visibly. Source checks, wheel installation, real services, model behavior, GPU results and a candidate's [GitHub Actions](https://github.com/inferiorMouse/Ergora/actions) (`portability.yml`, `quality-gates.yml`) retain their own evidence.

## Understand and extend

The [Engineering Chronicles](docs/chronicles/01-trusted-core.md) trace design decisions back to field experiments and failed attempts in eight essays.

Start with the [design principles](docs/design/overview.md), [architecture](docs/architecture/current.md), [source ownership map](docs/architecture/module-map.md) and [component change protocols](docs/architecture/component-change-protocols.md). [Format contracts](docs/architecture/contracts/formats.md) and [content identities](docs/architecture/contracts/identities.md) describe distinct persisted inputs and digests. Contributors read the root [cooperation rules](AGENTS.md) and [current plan](docs/PLAN.md).

The separate [editor comparison example](examples/editor-comparison/README.md) has its own Node build requirements. Use `ergora workflow plumbing candidate-check --help` for standalone fixed checks.

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and [third-party notices](THIRD_PARTY_NOTICES.md).
