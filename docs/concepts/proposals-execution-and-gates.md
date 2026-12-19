# Proposals, Execution, and Gates

English · [简体中文](../zh-CN/concepts/proposals-execution-and-gates.md) · [Documentation](../README.md)

Ergora divides multi-agent work into three separate authorities: proposing changes, executing runs, and approving results. An Agent message alone never approves code or promotes an experiment.

## Three separate authorities

| Stage | Who acts | Authority ceiling | Output produced |
|---|---|---|---|
| 1. Proposal | Read-only specialist Agents | `write: []`, `shell: false`, `formal_execution_authorized: false` | Advisory maps, designs, and review reports (`evidence-report`) |
| 2. Execution | Operator-authorized Job | Frozen request, tool grant and deadline | Original handle, observations and artifacts |
| 3. Acceptance | Project owner and independent reviewer | Exact candidate, trusted checks and required review | Recorded decision for that candidate |

![Ergora separation of duties and trusted gate terminal demo](../assets/demos/gates-and-contracts.svg)

## Five distinct evidence tiers

The offline tutorial stops at tier 3. An optional successful invocation adds tier 4. Tier 5 needs authorized measurement and a project decision.

1. **Input specification** records the intended workload, resources and acceptance requirements.
2. **Frozen proposal contract** binds the digest from your own manifest receipt (`execution_authorized: false`).
3. **Static admission receipt**: `check-input` checks prompt size and permission ceilings without running a model.
4. **Advisory model receipt** records the evidence report and its source identities.
5. **Measured evidence and adoption**. Inspect paired observations and quality checks from the original Jobs. The project owner decides whether the candidate meets the acceptance criteria.

## Preserving negative results

Keep the original Job receipt, candidate identity, failed checks and missing evidence with the run. Later rounds can read those results before spending more budget.

## Next reading

- [Hand off a specialist proposal](../training/proposals.md)
- [Measure bounded rounds](../training/controllers.md)
- [Read original evidence and export the exact candidate](../development/evidence-and-export.md)
