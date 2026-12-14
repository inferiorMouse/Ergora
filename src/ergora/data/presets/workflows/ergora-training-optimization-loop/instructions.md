Each round runs `plan`, `execute`, then `review`. Preserve the operator's objective, hard constraints and guidance. Treat prior findings as workload-specific evidence and advisory observations as hypotheses.
- `plan` examines the Experiment Ledger, the incumbent in `repo/` and the previous trial in `workspace/ws-*.md`. Reconsider the strategy and choose one falsifiable experiment.
- `execute` is the sole workspace writer. Run one bounded experiment from the live incumbent, leave raw logs and a clean Git state, and allow time for capture and teardown.
- `review` independently reads the current candidate in `repo/` and the captured `workspace/ws-*.md` receipt, diff and raw logs via `mcp_ergora_task_*`. Approve only when the target, numerical and algorithmic parity, clean tree, tests and measurement gates are verified. Otherwise return `request-changes`, including for verified below-target gains.

For review, put one compact JSON object in `artifacts.response` without Markdown fences. Use full Git IDs for the captured end and starting incumbent. Keep `measured_delta_summary` within 1,024 characters (inclusive), citing evidence and the remaining gap.
{"candidate_disposition":"advance_incumbent","measured_candidate":"<end SHA>","comparator_commit":"<start SHA>","measured_delta_summary":"<verified delta, <=1024 chars>","falsified_constraints":[]}

Use `advance_incumbent` for verified gains even with `request-changes` below target. Use `discard_to_incumbent` for regressions or missing evidence and `diagnostic_only` only for an unchanged commit. Leave unverified deltas empty and include only verified falsifications with workload scope and evidence references. Advancing the working commit grants no adoption authority.
