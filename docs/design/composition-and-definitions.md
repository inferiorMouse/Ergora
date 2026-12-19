# 3. Composition, context and Skills

English · [简体中文](../zh-CN/design/composition-and-definitions.md) · [Documentation](../README.md) · [Design overview](overview.md)

Suppose two reviewers need the same diff, but only one needs a guide to allocator traces. Attaching that guide to the root makes every descendant pay for it. Putting the author's interpretation there also compromises a blind review. Placement affects cost, visibility and independence.

## Three layers with different owners

| Layer | What belongs here | Example for a memory regression |
|---|---|---|
| Host | Verified facts, tool contracts, limits and enforced permissions | Bind the candidate digest, expose permitted traces and enforce read-only access. |
| Workflow | Dependencies, handoffs, review obligations and settlement | Route the capture to a reviewer and require a verdict before promotion. |
| Skill | Domain procedure and judgment, with specialist references | Compare allocated, reserved and device memory at the same point in the step. |

Repeating a rule in all three layers creates three places for it to drift. A new numerical threshold belongs in the frozen evaluation contract. A better way to interpret allocator output can change in a Skill without granting anyone a new tool.

## What the compiler freezes

[Composition](../../src/ergora/definitions/workflows.py) resolves each definition by kind, ID, version and digest. The same definition can appear twice with different instance paths, dependencies and budgets. A `depends_on` edge orders work. A named input port identifies the data to consume. An ordering edge alone does not specify which result bytes belong in a prompt.

A leaf inherits ancestor instructions, context and Skills. Permission requests must fit the parent ceilings and root grant. The compiler checks the expanded DAG, including branches the operator might never dispatch. The grant bounds admission. [Process isolation](execution-and-data-plane.md) determines what running code can actually reach. In particular, a network declaration alone cannot confine a shell.

Preview exposes the expansion and costs. Freezing binds the accepted manifest, asset tree and grant. Publishing a revised child leaves existing parent pins intact. Updating a shared Skill deliberately means revising the relevant references and checking the affected roots. [Composition guide](../definitions/workflows/compose.md) · [Revision impact](../definitions/workflows/revisions.md)

## Progressive disclosure without mutable dependencies

Keep portable domain Skills independent of a particular client or repository layout. A curated `SKILL.md` can explain how to tell a memory leak from a transient peak, with diagnostic examples under `references/`. Put a repository's unusual test command and local data layout in its own instructions or repository-local Skill. An outer client's discovery of that directory does not import or authorize it in Ergora. See the [environment reference](../operations/agent-environment-reference.md).

The [Skill validator](../../src/ergora/definitions/skills.py) checks that declared `optional_references` exist inside the frozen tree. They stay out of eager attachment text even when other attachments are inlined. An authorized Task MCP reader can fetch details as needed. Indexed material can save prompt space but adds reads and depends on the client having the appropriate tools. Include decision-critical facts in the initial brief. A read audit records delivery, with no guarantee of comprehension.

## Measure what actually reaches the leaf

New graph and Autopilot runs use `RENDER_POLICY = 3`. When compiling a shared prefix, the renderer places root resources and the shared task before local resources and the remaining task text. The prepared `shared_task_bytes` fixes the UTF-8 boundary. For a workflow port it covers the entire projected task. This avoids guessing the boundary from a heading repeated inside the input.

The [resource meter](../../src/ergora/graph/kernel.py) records compiled bytes, headroom, elapsed milliseconds and round index. Matching prefixes may be cacheable. Only provider counters and timings can establish actual cache savings. [Projection tests](../../tests/test_leaf_input_projections.py) exercise mismatched input and unsupported policy versions.

## Which choices deserve a new experiment?

The studies below measured specific 2025–2026 models and harnesses. They motivate experiments, never a universal prompt limit. Repeat the paired comparisons when a stronger model or major client revision arrives, holding task selection and permissions fixed.

| Primary evidence | What was measured | Retest in a coding workflow |
|---|---|---|
| [Chroma, Context Rot](https://research.trychroma.com/context-rot), July 2025 | In retrieval experiments across 18 models, performance degraded within context limits. Logically structured passages could be harder than shuffled ones. | Compare scoped evidence with full history at increasing lengths. Plant relevant-looking distractors and measure recovery of the needed fact. |
| [IFScale, arXiv:2507.11538](https://arxiv.org/abs/2507.11538), July 2025 | On business-report keyword constraints, the best of 20 models reached 68% accuracy at 500 instructions. Earlier instructions had an advantage. | Vary the number and order of workflow constraints. Score each obligation, including the last one. |
| [Gloaguen et al., Evaluating AGENTS.md, arXiv:2602.11988](https://arxiv.org/abs/2602.11988), February 2026 | Across generated and developer-written repository context settings, success did not generally improve and average inference cost rose by over 20%. | Compare minimal local guidance with an architecture overview on the same issues. Track success, input and cached tokens, and cost. |
| [SkillsBench, arXiv:2602.12670v1](https://arxiv.org/abs/2602.12670v1), February 2026 | Across seven agent-model configurations, curated Skills added 16.2 percentage points to average pass rate. Self-generated Skills had no average benefit. Effects varied across tasks. | Compare no Skill, curated and model-authored versions on held-out cases with the same verifier. Include regressions in the result. |

Even if all four comparisons reverse, access control, exact resource identity and blind separation still belong to the host.
