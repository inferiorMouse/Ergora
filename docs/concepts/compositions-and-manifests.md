# Compositions and Manifests

English · [简体中文](../zh-CN/concepts/compositions-and-manifests.md) · [Documentation](../README.md)

A Workflow composition arranges specialist Agents and child Workflows into a versioned directed acyclic graph (DAG). A frozen manifest locks that expanded graph into an immutable directory before any task runs.

## Three graph relationships

Every composition combines three explicit relationships:

1. **Structural inheritance**: Parent Workflows pass complete instructions, Skills, and context down to every descendant node.
2. **Control dependencies (`depends_on`)**: Edges define which upstream stages finish before downstream nodes start.
3. **Named data ports (`inputs` and `outputs`)**: Ports name exactly which upstream outputs feed each downstream stage.

```mermaid
flowchart LR
  Task["task"] --> Plan["plan"]
  Plan -->|"plan.result"| Execute["execute"]
  Execute -->|"execute.result"| Review["review"]
```

## Preview, freeze, and check

Ergora never executes an unreviewed graph directly from a preset name. Every static composition follows a three-step lock:

1. **Preview (`ergora workflow preview`)**: Expands all child nodes against your `grant.json`, computes total instances and material bytes, and prints `preview_sha256`.
2. **Freeze (`ergora workflow plumbing freeze-manifest`)**: Requires `--preview-sha256 "$PREVIEW_SHA"` and writes a complete manifest directory containing every pinned definition and asset.
3. **Check (`ergora workflow plumbing verify-manifest`)**: Recomputes the manifest digest offline to show that nothing changed on disk.

## Concrete `demo-opt` example

The [Getting Started guide](../getting-started.md) freezes `evidence-report` and prepares `root/author` in a self-contained directory with the exact task, compiled prompt and resources. Editing the original task file keeps the frozen copy intact.

## Static manifests vs live execution

Freezing records a manifest. Running a leaf or graph additionally requires admission against the frozen inputs and grant.

## Next reading

- [Compose and freeze a workflow](../definitions/workflows/compose.md)
- [Workflow data and execution contracts](../definitions/workflows/contracts.md)
- [Invoke and inspect one frozen workflow leaf](../definitions/workflows/leaf-calls.md)
