# Best practices for development and review

English · [简体中文](../zh-CN/operations/best-practices.md) · [Documentation](../README.md)

## Choose a workflow

| What you need | Preset | What to prepare |
|---|---|---|
| Independent review of a frozen change | `engineering-review` | Exact base, head, requirements and check output |
| Implement a known change and review it | `dev-loop` | A writable workspace, observable acceptance criteria, and optional [`inputs.acceptance_checklist`](autopilot.md#host-frozen-acceptance-checklist) |
| Diagnose a failure before editing | `troubleshoot-loop` | The smallest reproduction and original failure logs |
| Compare training improvements | `training-optimization-loop` | A fixed workload, quality floor, measurement method and resource budget |
| Optimize inference serving under SLO gates | `inference-optimization-loop` | A frozen serving workload, latency/throughput SLOs, modality quality floor and measurement contract |

Check the installed versions with `ergora workflow presets`. Keep the [installation receipt](../definitions/workflows/compose.md) with the run configuration.

## Split a large merge request

When a diff exceeds the [packet limits](../review/materials.md), run `plan` with local commit IDs and a fresh output directory. Before separating related changes, use `compaction-index` on the same range to find Python callers, clones and wrappers.

```sh
ergora review plan PROJECT_DIR --repository-id PROJECT --base BASE_OID --head HEAD_OID --directory review-plan --emit-slices
ergora review compaction-index --repo PROJECT_DIR --base BASE_OID --head HEAD_OID --json
```

Inspect each proposed slice. Keep a behavior, its failure cases and its tests together. A static match can miss a plugin registration or group two callers with different contracts. Verify both before deleting or merging code. For a development or troubleshooting run, attach the compaction Skill to the writer and the independent reviewer.

```sh
ergora run start ./dev.json \
  --leaf-skill root/develop=ergora-mr-compaction \
  --leaf-skill root/review=ergora-mr-compaction
```

Start at the original candidate `H0` and supply the review base in `inputs.extra.review_base`. The workspace receipt's `change_metrics` compares each candidate with the round start, `H0` and the review base. Report net lines and gross churn to explain the change. A migration may grow the diff. Recheck consumer compatibility and the requested end state against `H0` even when the latest round passes.

Use `inputs.extra.slice_budget` for advisories and warnings. Only explicit `inputs.extra.hard_constraints.slice` limits bind acceptance for the round, cumulative change or whole MR (`mr` requires `inputs.extra.review_base`). For indivisible work, record the reason at final approval with `ergora run decide RUN_ID approve --waive-slice-budget "reason"`. [Budget example](autopilot.md#change-budgets-and-interrupted-attempts)

## Resolve findings across rounds

1. For an incremental fix, prepare a new packet and pass `--prior-review PREVIOUS_RUN_ID` with the same project, requirements, baseline and scope. After an architectural pivot, a large deletion or removal of the mechanism under review, omit that option and review the surviving design afresh. Check `rotation_achieved` for actual model-family rotation. [Re-review procedure](../review/invoke-and-aggregate.md)
2. During `re_review`, revisit only unresolved blockers, remediation regressions or decisive new evidence. From round two onward, raise no new structural P1s on lines unchanged since round one.
3. For a disputed P1, inspect `ergora run status RUN_ID --format human`. At final approval, pass `--adjudicate` with a JSON object or `--adjudicate-file` with a JSON array. Record `finding_id`, `disposition` (`dismissed` for a false positive or `accepted-risk`), `reason` and `evidence_ref`. This approves the run and preserves the original verdicts. It cannot turn a dissenting `all_reviews_approved` into true. Unlisted blockers remain open. [Worked example](../review/invoke-and-aggregate.md#recheck-earlier-objections)

## Protect regression coverage

Use the [testing guide](../architecture/testing.md) to select an independent oracle and check what must survive a deletion.
