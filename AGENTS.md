# Working on Ergora

[Current work](docs/PLAN.md) · [Source owners](docs/architecture/module-map.md) · [Component contracts](docs/architecture/component-change-protocols.md)

- Preserve the six-stage execution contract, exact candidate and workload identity, trusted checks and independent review. Historical evidence retains its original scope. Performance claims need comparable measurements and verified quality.
- Preserve permissions, blind isolation, original operation identities, durable attempts before external sends, reconciliation after uncertain effects, nonrenewable budgets, STOP and owned-process cleanup.
- Maintain one current implementation per behavior. Change the semantic owner and its consumers together. Report missing optional capabilities explicitly. Coordinate shared boundaries before changing them. When a **mechanizable** failure class or bug recurs twice or more, eliminate the root cause first or extend an existing deterministic tool, check, schema, or diagnostic (building a standalone tool only when existing checks cannot cover it); keep pure design/judgment guidance advisory.
- Verify the affected behavior and its failure paths. Use a fresh independent review for a coherent integration batch, including the requirements, baseline, full changes and validation. An existing formal final review can cover the batch. See the [review guide](docs/review/invoke-and-aggregate.md) and [testing guide](docs/architecture/testing.md).
- Keep secrets, runtime data and machine-specific paths out of public files. Use the [delivery guide](.agents/skills/ergora-development-delivery/SKILL.md) for CI, release qualification and activation. Distinguish source checks, installed behavior and live results.
