# Agent Environment and Skill Hygiene — A Reference Design

English · [简体中文](../zh-CN/operations/agent-environment-reference.md) · [Documentation](../README.md)

This reference illustrates how a team might organize the environment around its coding agents. You own that environment. Adapt the examples to the discovery, trust and security policies of your clients. Ergora requires none of these conventions.

## 1. Design the outer environment

```text
General engineering judgment
            ↓
Workspace contracts
            ↓
Session capability discovery
            ↓
Task-selected portable Skills
            ↓
Coding-agent client
            ↓
Optional Ergora invocation
```

Instructions describe desired behavior. A probe reports facts about this session. A Skill explains how to use a capability. Only the applicable host policies and explicit grants authorize actions. For example, discovering a test runner tells you nothing about permission to run project code.

Standard OpenAI-compatible, Gemini, Claude and Pi clients can have different instruction precedence, hook formats and discovery roots. Check the client version in use. Restricted Ergora invocations can suppress ambient settings, hooks and Skills. Discovery by an outer client never imports a resource into Ergora.

## 2. Four core principles

1. **Exercise independent judgment.** Reconsider a decision when evidence changes, regardless of past effort. Preserve explicit requirements and explain consequential disagreements.
2. **Use 75/25 as a reminder to consider subtraction first.** Ask what happens if you leave the system alone, remove a redundant step, reuse a tool or fix one caller. Add capability when evidence justifies it. Protect proven checks and fast paths. The ratio is a practical heuristic with no measured optimum or deletion quota.
3. **Test where the failure can happen.** Choose the smallest real workload that exposes the relevant hardware, storage, concurrency and default settings. A local test cannot settle a shared-storage race.
4. **Discover tools on demand.** Start with capability names. Read the relevant instructions and specialist references only when a task calls for them.

Authorization, independent acceptance and durable evidence remain necessary as models improve. Instruction length, reasoning effort and the usefulness of a Skill depend on the model and client. After upgrades, compare both approaches on the same held-out tasks and budget. Check correctness, missed constraints, elapsed time and cost.

## 3. Thin instruction layers

Put reusable judgment in `<client-config>/<global-instructions>`.

```markdown
# Engineering judgment

- Separate observations, assumptions and open questions.
- Revise the approach when stronger evidence appears.
- Check existing implementations and tools before adding one.
- Verify the outcome and report coverage gaps.
```

Put local obligations in `<workspace>/AGENTS.md` or the equivalent file your client supports.

```markdown
# Workspace contracts

- Respect this repository's ownership and compatibility rules.
- Preserve authorization, recovery and performance guarantees.
- Exercise the real failure conditions before delivery.
- Keep one current owner for each operational decision.
```

Check which files the client inherits and in what order. Keep each rule at its narrowest useful scope. Resolve conflicts using the documented precedence and repository ownership. If authority is unclear, clarify the disputed action before proceeding.

## 4. Reasoning and session selection

This TOML-shaped pseudoconfiguration illustrates independent choices. Translate the fields into the documented schema of your client. Keep approval, sandbox and approved network routing decisions with the host. Reference credentials by environment-variable name only.

```toml
[profiles.routine]
model = "<model-fast>"
reasoning = "standard"

[profiles.deep]
model = "<model-deep>"
reasoning = "high"

[session]
continuity = "task-dependent"

[provider]
credential_env = "MODEL_API_KEY"
```

| Work | Example choice | Verification |
|---|---|---|
| Local change with known behavior | `routine` | Reproduce the defect and run targeted tests |
| Ambiguous cross-module failure | `deep` | Check primary sources and seek independent critique |
| Iterative optimization | `continuous-session` | Retain original measurements and request fresh milestone review |

Continuity is a session strategy that can accompany either profile. Record the requested effort, what the provider actually confirms, result quality and cost separately. Mark unobserved behavior as unknown.

## 5. One-shot startup capability discovery

At `SessionStart` a trusted host can run a short probe once and discard the process. This zero-daemon design leaves no recurring background work. Startup still takes time. Measure it on the target machine.

```python
import json
import shutil

tools = ("git", "rg", "jq", "pytest")
print(json.dumps({
    "available_tools": [name for name in tools if shutil.which(name)],
    "workspace_storage": "unknown",
}))
```

Example event binding, in schematic form. Use a trusted interpreter and search path, a working directory outside the checkout and an independently managed hook. The probe only checks names. It never runs the discovered tools, installs packages, contacts a service or edits a repository.

```yaml
event: SessionStart
command: ["python3", "-I", "<trusted-config>/hooks/session-probe.py"]
timeout_seconds: 2
```

A client-specific adapter enforces the timeout and validates the JSON object. Accept only names from the allowlist and a known storage category. This probe always returns `unknown` for storage. Discard unexpected fields and malformed reports. Never forward raw diagnostics, absolute paths, environment values or secrets.

Test a normal report and a search path missing one executable. The missing name should disappear. On an unsupported platform, timeout or invalid payload, mark discovery unavailable and verify prerequisites separately before using a tool.

## 6. A single source for portable Skills

Keep one editable directory per reusable Skill. Prefer native discovery. If a client safely follows links, expose selected directories without replacing existing client roots. Keep project-only material in the project. These examples install nothing.

```text
~/.agents/skills/
├── source-outline/
│   ├── SKILL.md
│   └── references/language-support.md
├── structural-search/
│   ├── SKILL.md
│   └── references/patterns.md
└── change-review/
    ├── SKILL.md
    └── references/evidence.md

<client-A>/skills/source-outline/ → ~/.agents/skills/source-outline/
<client-B>/skills/structural-search/ → ~/.agents/skills/structural-search/
<workspace>/.agents/skills/
```

### Source outline

```markdown
---
name: source-outline
description: Map unfamiliar files before detailed inspection.
---

Locate declarations and imports with an available syntax-aware tool.
Read the corresponding source ranges and report unresolved relationships.
For unsupported languages, consult references/language-support.md.
```

### Structural search

```markdown
---
name: structural-search
description: Find syntax patterns and their callers.
---

Select the source language and a representative call such as sample(value).
Check installed tool help and inspect matches in context before editing.
For composite patterns, consult references/patterns.md.
```

### Change review

```markdown
---
name: change-review
description: Review a pinned change against its requirements.
---

Identify the baseline, candidate and intended behavior.
Check callers, failure paths and tests in proportion to risk.
Use references/evidence.md for evidence examples.
Report reproducible findings and uncertainty. Zero findings is valid.
```

## 7. Six-step context and Skill hygiene checklist

| Step | Action | Observable outcome |
|---|---|---|
| 1. Inventory and prune | Remove dead or duplicate Skills, resolve conflicts and move project-only ones into the workspace. | Each discoverable Skill has a purpose and owner. |
| 2. Reveal detail on demand | Keep triggers, limits and common operations in `SKILL.md`. Put specialist details in `references/`. | A routine task loads only relevant instructions. |
| 3. Retire incident-specific rules | Replace repeated prohibitions and mandatory finding counts with a fix or regression test. | Each remaining restriction protects a current invariant. |
| 4. Reduce MCP exposure | Compare discovery overhead, capabilities and permissions with structured CLI alternatives. Retain stateful or permission-scoped tools where needed. | Unused tools disappear while isolation and functionality remain intact. |
| 5. Archive obsolete material | Update live instructions in place. Move old plans, drafts and temporary output outside discovery and publishing roots. | Searches find the current specification. |
| 6. Reconcile client settings | Remove stale trust entries, plugins, hooks, model references and environment assumptions. | Fresh sessions show the intended capabilities and permissions. |

For actual Ergora behavior, consult [installation and authentication](../agents/configuration.md), [backend modes](../agents/backends.md), [agent definitions](../definitions/agents.md), [resource revisions](../definitions/resources.md), [grants and budgets](../definitions/workflows/permissions.md) and the [preset catalog](../definitions/workflows/compose.md). [Autopilot](autopilot.md) explains selection and freezing, [Skill evaluation](../improvement/skills-and-evaluation.md) covers import, adoption and rollback, and [formal review](../review/invoke-and-aggregate.md) covers independent validation.

Finish with a fresh session and a representative task. Compare discovered tools with actual availability, inspect the context for irrelevant material and credentials, then repeat with a missing tool. Confirm the client reports the gap and still requires the same evidence for acceptance.
