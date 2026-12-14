# 提案、执行与证据门禁

[English](../../concepts/proposals-execution-and-gates.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

Ergora 将多 Agent 协作拆分为三项独立权限：提出方案、执行运行与批准结果。任何 Agent 消息本身都不能批准代码或放行实验。

## 三权分离模型

| 阶段 | 执行主体 | 权限边界 | 产出物 |
|---|---|---|---|
| 1. 提案 | 只读专家 Agent | `write: []`、`shell: false`、`formal_execution_authorized: false` | 参考性流程图、方案与审查报告（`evidence-report`） |
| 2. 执行 | 操作人授权的作业 | 冻结请求、工具授权与截止时间 | 原始句柄、观测与产物 |
| 3. 验收 | 项目负责人及独立审查者 | 确切候选、可信检查和必需审查 | 该候选的决策记录 |

![Ergora 职责分离与可信门禁终端示范](../../assets/demos/gates-and-contracts.svg)

## 五层证据边界

`demo-opt` 示例可获得参考性的模型回执。第五层需要单独授权的测量和项目决策。

1. **输入规范**记录预期负载、资源与验收要求。
2. **冻结提案合同**：不可变清单摘要（`624aca99...`，`execution_authorized: false`）。
3. **静态准入回执**：`check-input` 核查提示词体积与权限上限，不调用模型。
4. **参考性模型回执**记录证据报告及其来源标识。
5. **实测证据与采用**。检查原始作业的配对观测和质量检查，由项目负责人判断该候选是否满足验收条件。

## 保留负结果记录

保存原始作业回执、候选标识、失败检查和缺失证据，供后续轮次在使用更多预算前查阅。

## 延伸阅读

- [交接专家提案](../training/proposals.md)
- [测量有界轮次](../training/controllers.md)
- [读取原始证据并导出精确候选](../development/evidence-and-export.md)
