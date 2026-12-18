# Workflow composition and prompt rendering

English · [简体中文](../zh-CN/design/composition-and-definitions.md) · [Documentation](../README.md) · [Design philosophy](overview.md)

## Resources, permissions and dependencies

A workflow supplies its full ancestor instructions, context and Skills to its leaves. Children narrow permissions under the grant. Control dependencies determine when a node becomes ready. Named ports bind inputs to their original producers. Preview and freeze bind this expansion to the versioned resource tree. The package includes workflow presets and a shared Skill library in `src/ergora/data/presets/skills/`. [Compose and freeze](../definitions/workflows/compose.md)

## Stable prompt prefixes

New graph and Autopilot runs use `RENDER_POLICY_V3`. Root resources and shared task context precede the dispatch header and leaf-specific material. The prepared input records the header byte offset so verification can reproduce even prompts containing similar headings. Historical runs use their frozen render policy. Identical initial bytes can benefit from provider-side KV prefix caching. The receipt measures the compiled bytes and headroom. Cache hits, cost and latency require separate observations. [Prompt evidence](../delivery/autopilot-prompts.md)
