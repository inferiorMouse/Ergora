# Review pretraining and posttraining code

English · [简体中文](../zh-CN/review/training.md) · [Documentation](../README.md)

Use the [pretraining review Skill](../../src/ergora/data/presets/skills/ergora-pretraining-reviewer/SKILL.md) to review effective tokens, loss and masks, update clocks, precision, collectives, state and recovery. Use the [posttraining review Skill](../../src/ergora/data/presets/skills/ergora-posttraining-reviewer/SKILL.md) to review the actual SFT, preference or RL algorithm, sample and feedback relationships, policy and reward versions, and asynchronous recovery. The Skills document their upstream methods and adaptations.

## Prepare a reviewer and complete input

1. Follow the [local material guide](materials.md) to freeze the original requirements, exact base and head, full changes, actual callers, configuration and original checks.
2. Copy the complete selected Skill into a custom Agent bundle's `skills/` directory, [declare its path and tree digest](../definitions/agents.md), and publish a new Agent version. Derive the orthogonal correctness Agent or define a separate domain reviewer. Publish the selected review root with the new exact reference.
3. Use [frozen review and leaf calls](invoke-and-aggregate.md) to prepare the complete manifest and invoke every selected reviewer against the same source, or pass the frozen review packet directory via `ergora workflow autopilot start --review-packet <dir>` with `engineering-review`.

Each instance inherits complete resources and permission ceilings along its structural path. When using `task-mcp`, verify attachment reads. Aggregate original replies from the same exact source and manifest, preserving missing materials, unrun checks and dissent.

## Generate CPU contract examples in one step

From a source checkout containing this script, run it with an interpreter that has Ergora installed:

```bash
python examples/review/training_domains.py --directory ./training-review-demo
```

The directory must not exist. The script only creates two new example Git repositories, executes **CPU arithmetic functions written in this script**, saves manually derived oracles and base / regression / valid commits, and generates four exact review packets:

- `pretraining/regression-packet`: microbatch means with unequal effective token counts change the all-token mean objective; `valid-packet` changes grouping while retaining the same objective.
- `posttraining/regression-packet`: losing the mask for fixed response-token contributions lets prompt / padding enter the objective; `valid-packet` changes the values, positions, and counts of masked items while retaining the response objective.

`examples.json` contains complete commits, scalar results, packet receipts, and SHA256 values; each packet includes original requirements, complete source / callers / configuration / standards, and original checks. Review each using [source-bound review invocation](invoke-and-aggregate.md). The examples involve no model / data downloads, GPU, real training, PPO / GRPO implementation, or multi-GPU proof; they check input delivery and these specific arithmetic issues, not an overall detection rate. The packet collector itself still does not execute project checks.

## Interpreting results

A confirmed issue should include a commit / source location, a reachable scenario under the actual configuration, consequences, and a minimal correction; list assumptions, missing materials, and unrun checks separately. Pretraining review should prevent silent changes to averaging or update clocks; post-training review should identify the algorithm before checking sample / weight / feedback relationships. Current results follow the original reviewer's `approve / request-changes` contract, retaining coverage and gaps in the response; independent external review opinions do not publish platform reviews, merge branches, or grant adoption authority.

Continue: [Prepare and verify exact review material](materials.md) · [Invoke and aggregate frozen reviewers](invoke-and-aggregate.md).
