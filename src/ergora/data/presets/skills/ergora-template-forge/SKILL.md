---
name: ergora-template-forge
description: Design or revise a workflow template when a caller needs a change to its outputs, method or wiring.
---

## Scope and subtraction

Trace the caller's input to its decision. Try deletion or a Skill edit first. Compose installed workflows and share parameter resolvers. Each new leaf needs a distinct output and a named consumer.

## Atomic proposal

The author returns one unfenced JSON object encoded as a string in `artifacts.response`, at most 4,096 UTF-8 bytes.

- Set `action` to `reuse`, `edit`, `new` or `no-change`.
- Bind `base` to the supplied incumbent ID, version and digest, or the exact catalog snapshot identity for a new definition.
- In `change`, give one exact before/after patch or complete files for one atomic change. For reuse, identify the selected definition. For no-change, give the reason. If the base is missing or the change exceeds capacity, return no-change and name the gap.
- In `alternative`, give the smallest alternative considered and its effect on the caller.
- In `pairs`, give at least one defective input and its clean sibling. Name the trigger, observable failure and expected result on each.

## Delivery and ablation

Give each rule one owner. Grant exploration, coding, optimization, diagnosis and review leaves the read, query and probe tools their work needs.
Enforce resource queuing and descendant cleanup silently. Reserve other hard gates for irreversible external effects and clean final acceptance.
Inline the minimum method for text-only and task-mcp. Cite available bytes. Keep static leaf prompts within 12,000 UTF-8 bytes and size successor inputs with predecessor results.

Specify how to remove one section or leaf, reconnect its consumer and replay both siblings at matched budget. Predict which observable result would change.

## Independent grading

Never grade or promote your own proposal. An independent owner freezes the external suite, runs ablate and verify, and decides promotion.
