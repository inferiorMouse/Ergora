# 开发与审查最佳实践

[English](../../operations/best-practices.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 选择工作流

| 需求 | 预设 | 准备材料 |
|---|---|---|
| 独立审查冻结的变更 | `engineering-review` | 确切的基线和候选提交、原始需求及检查输出 |
| 实现并审查已明确的改动 | `dev-loop` | 可写工作区和可观察的验收条件 |
| 修改前先诊断故障 | `troubleshoot-loop` | 最小复现步骤和原始失败日志 |
| 比较训练优化方案 | `training-optimization-loop` | 固定负载、质量下限、测量方法和资源预算 |

用 `ergora workflow presets` 核对安装版本。将[安装回执](../definitions/workflows/compose.md)与运行配置一起保存。

## 拆分大型合并请求

差异超过[材料包限制](../review/materials.md)时，用本地提交 ID 和新的输出目录运行 `plan`。拆开相关变更前，对同一范围运行 `compaction-index`，查看 Python 调用方、重复代码与包装函数。

```sh
ergora run review plan PROJECT_DIR --repository-id PROJECT --base BASE_OID --head HEAD_OID --directory review-plan --emit-slices
ergora run review compaction-index --repo PROJECT_DIR --base BASE_OID --head HEAD_OID --json
```

逐个检查建议的切片。将同一行为、失败场景和相关测试放在一起。静态匹配可能漏掉插件注册，也可能将契约不同的调用方归为一类。删除或合并代码前要核实这两点。在开发或排障工作流中，为实现者和独立审查者同时附加精简技能。

```sh
ergora workflow autopilot start ./dev.json \
  --leaf-skill root/develop=ergora-mr-compaction \
  --leaf-skill root/review=ergora-mr-compaction
```

从原始候选 `H0` 开始，用 `inputs.extra.review_base` 指定审查基线。工作区回执的 `change_metrics` 将每个候选分别与本轮起点、`H0` 和审查基线比较。报告行数净增减与增删总量，用于说明改动。迁移可能扩大差异。即使最近一轮通过，也要对照 `H0` 复查调用方兼容性，确认达到要求的迁移目标。

用 `inputs.extra.slice_budget` 设置提示和预警。只有在 `inputs.extra.hard_constraints.slice` 中显式配置的单轮、累计或整个合并请求的限制才约束验收（`mr` 需要 `inputs.extra.review_base`）。确实无法拆分时，在最终批准阶段用 `ergora workflow autopilot decide RUN_ID approve --waive-slice-budget "reason"` 记录豁免理由。[预算示例](autopilot.md#变更预算与中断恢复)

## 处理多轮审查意见

1. 修复后为新候选准备新材料包，启动 `engineering-review` 时传入 `--prior-review PREVIOUS_RUN_ID`。保持项目、需求、基线和范围不变。符合条件的默认绑定会自动轮换模型家族。发生回退后检查 `rotation_achieved`，也可用 `--no-swap-review-models` 关闭轮换。
2. `re_review` 只复核未解决的阻塞项、修复引入的回归或决定性新证据。从第二轮起，对首轮以来未改动的行，不再新增结构性 P1。
3. 对有争议的 P1，先查看 `ergora workflow autopilot status RUN_ID --format human`。最终批准时，用 `--adjudicate` 传入 JSON 对象，或用 `--adjudicate-file` 传入 JSON 数组。记录 `finding_id`、`disposition`（误报选 `dismissed`，接受已知风险选 `accepted-risk`）、`reason` 和 `evidence_ref`。裁决会批准本次运行并保留原始评审结论。有异议时，`all_reviews_approved` 仍为假。未列出的阻塞项保持开放。[操作示例](../review/invoke-and-aggregate.md#复核既有异议)

## 保护回归覆盖

按[测试指南](../architecture/testing.md)选择独立的判定依据，并在删除测试前核对必须保留的覆盖。
