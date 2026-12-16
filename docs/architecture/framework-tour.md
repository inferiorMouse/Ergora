# Follow a workflow from definition to receipt

English · [简体中文](../zh-CN/architecture/framework-tour.md) · [Documentation](../README.md) · [Architecture contract](current.md)

## Freeze the inputs

Choose one of seven presets with `ergora workflow presets`. Installation resolves the versioned root, nested workflows, agents and shared Skills. Preview under a grant, inspect the expanded paths and freeze that preview digest. The manifest fixes the input to later admission. [Getting started](../getting-started.md)

## Dispatch a ready leaf

The standalone runner in `agents.workflows.graph_execution` and the Autopilot scheduler both call `graph.kernel.run_round`. The owner first settles finished work, then reserves dependency-ready leaves within the remaining global and ancestor concurrency limits. The original reservation precedes the send. `definitions.workflows.RENDER_POLICY` places shared resources and task context before the dispatch-specific text. `resource_meter` associates byte counts, headroom, elapsed milliseconds and round index with the attempt.

## Decide the next round

`graph.loop.LoopNode` checks STOP and enforces the original round cap. With a metric target, it checks a finite observation in the requested direction. Experiment cards and falsified constraints carry validated feedback. A Temporal caller can checkpoint, wait and continue under the original deadline. [Bounded rounds](../training/controllers.md)

## Observe the original Job

A command Job requires a selected root request, shell permission and an explicit tool grant. Save the provider handle for observation, cancellation and artifact reads. After a lost reply, reconcile the local process or Kubernetes Job UID and its Pods through that handle. [Module map](module-map.md)
