# Bound Autopilot rounds and benchmark Jobs

English · [简体中文](../zh-CN/training/controllers.md) · [Documentation](../README.md)

The bundled `training-optimization-loop` has `root/execute` and `root/review`. Use the [optimization trial settings](../operations/autopilot.md#optimization-trials) for that preset. The following example is a custom graph where you define a feedback node named `feedback`.

Define a workflow with a proposal Agent, a tool and a feedback Agent. Set `budget.max_rounds` in the Autopilot configuration. Each round runs the frozen DAG. The operator can pause before or after a leaf and inspect its original receipt.

```yaml
loop:
  feedback_node: root/feedback
  metric: samples_per_second
  comparison: at_least
  target: 120
budget:
  max_rounds: 3
```

The selected feedback Agent returns a JSON string in `artifacts.response` with the maps or lists `metrics`, `experiment_cards` and `falsified_constraints`. Each constraint references an experiment card by ID. Subsequent rounds receive the validated cards and constraints in their feedback notes. The run records the boundary decision and retains each completed round. The comparison controls whether another round runs. Measured adoption retains its original evidence checks, required reviews and configured acceptance gate.

A tool node selects `job.local` or `job.k8s`. Bind its `request` port to an operator-supplied root input and grant shell permission in the containing workflow. Autopilot reads the root tool input from `inputs.extra`. A local request contains `command` (literal argv) and `timeout_seconds`. Kubernetes also requires `image`, `namespace` and `context`. Explicitly grant each selected capability with `ergora run start CONFIG --allow-tool job.local`. Graph inspection reads the recorded operation ID and result.

The tool grant freezes a wall-clock deadline for the job graph. Checkpoint waits count against that deadline. When a coordinator is lost, advance or stop the original run to reconcile the retained provider handle. A pending Kubernetes deletion keeps the run stopping until the original Pods drain.
