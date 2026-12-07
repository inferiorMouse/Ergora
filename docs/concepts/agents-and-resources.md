# Agents and Resources

English · [简体中文](../zh-CN/concepts/agents-and-resources.md) · [Documentation](../README.md)

In Ergora, an Agent is a versioned specialist package, not a raw model name. Separating specialist definitions from model backends lets you reuse engineering roles across Codex, Claude Code, and custom providers.

## Specialist packages and shared resources

Each Agent definition has an immutable `id`, `version`, and content digest. A definition binds three kinds of versioned resources:

- **Instructions (`instructions`)**: Role contract and output schema rules (such as the `training-flow-map` contract for `ergora-training-flow-analyst@1.1.4`).
- **Skills (`skill`)**: Reusable domain directories containing `SKILL.md` plus optional reference files and scripts.
- **Context (`context`)**: Fixed background documents attached to every call (such as `environment-change-record.md`).

When a Workflow includes an Agent, Ergora attaches every ancestor resource from root to leaf.

```mermaid
flowchart TD
  Root["Workflow Root: ergora-training-flow-map@1.1.5"] --> Res["Inherited workflow instructions"]
  Res --> Leaf["Leaf Agent: ergora-training-flow-analyst@1.1.4"]
  Binding["Backend Binding: antigravity-cli / codex / claude-code / custom"] --> Leaf
  Leaf --> Prompt["Frozen Compiled Prompt + SHA-256 Digest"]
```

## Roles vs model backends

Ergora treats specialist role definitions and backend CLI bindings as separate layers.

| Layer | What it defines | Example from `demo-opt` |
|---|---|---|
| Specialist Agent | Domain role, instructions, Skills, and output contract | `ergora-training-flow-analyst@1.1.4` (`role: performance-analyst`) |
| Backend binding | CLI executable, model ID, reasoning effort, and auth route | `antigravity-cli` (`gemini-4-neon-xhigh`, `effort: xhigh`), or explicit override via `--allow-provider-switch` |

Switching backends requires selecting a model supported by the new backend. A backend failure does not silently fall back to another provider.

## Concrete `demo-opt` example

`training-flow-map` imports `ergora-training-flow-analyst@1.1.4` with the `performance-analyst` role and the declared Antigravity CLI backend. Publish a new version when revising the Agent. Existing manifests keep the original reference.

## What Agent definitions do not grant

Importing an Agent or attaching a Skill does not authenticate a CLI, run Skill scripts, or grant filesystem write authority. Authentication stays owned by each backend CLI, and runtime execution still passes admission checks.

## Next reading

- [Agent definitions](../definitions/agents.md)
- [Shared definition resources](../definitions/resources.md)
- [Configure and authenticate Agents](../agents/configuration.md) · [Backend selection](../agents/backends.md)
