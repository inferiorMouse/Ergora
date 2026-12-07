# 审查预训练与后训练代码

[English](../../review/training.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

使用[预训练审查 Skill](../../../src/ergora/data/presets/skills/ergora-pretraining-reviewer/SKILL.md) 核对有效 token、loss 与 mask、梯度累积和更新时钟、精度、并行通信、状态与恢复。使用[后训练审查 Skill](../../../src/ergora/data/presets/skills/ergora-posttraining-reviewer/SKILL.md) 核对实际 SFT、偏好优化或 RL 算法，以及样本、反馈、策略与奖励版本和异步恢复。Skill 正文记录了参考方法及其改编范围。

## 准备审查定义与输入

1. 先按[本地材料说明](materials.md)冻结原要求、准确 base/head、完整变更、真实调用方、配置与原检查。
2. 把选定的完整 Skill 目录加入自定义 Agent 包的 `skills/`，按[资源定义](../definitions/agents.md)声明路径与树摘要，发布新 Agent 版本。可从正交审查的正确性 Agent 派生，也可创建独立领域 Agent。调整审查根并固定新的精确引用。
3. 按[冻结审查与单叶调用](invoke-and-aggregate.md)准备完整清单，通过同一来源调用每个选定的审查者；若使用 Autopilot 并发正交审查，可直接通过 `ergora workflow autopilot start --review-packet <dir>` 将冻结材料包传入 `engineering-review`。

每个实例继承其结构祖先的完整材料和权限上限。选用 `task-mcp` 时核对实际附件读取。用同一精确来源和清单汇总全部原始审查结果，明确记录缺失材料、未执行的核验和不同意见。

## 一步生成 CPU 合同示例

在包含该脚本的源码检出目录中，使用已安装 Ergora 的解释器运行：

```bash
python examples/review/training_domains.py --directory ./training-review-demo
```

目标目录必须尚不存在。该脚本只创建两个新的示例 Git 仓库，执行**该脚本内编写的 CPU 算术函数**，保存手工推导的真值（oracle）以及基线 / 回归 / 合法提交，并生成四个精确的审查材料包：

- `pretraining/regression-packet`：在各 microbatch 有效 token 数不等时直接对 microbatch 均值取平均，改变了全 token 均值目标；`valid-packet` 改变分组方式但保持同一目标不变。
- `posttraining/regression-packet`：丢失固定 response-token 贡献的 mask，使 prompt / padding 进入目标函数；`valid-packet` 改变被屏蔽项的值、位置与数量但保持 response 目标不变。

`examples.json` 包含完整提交、标量结果、材料包回执与 SHA256 值；每个材料包都包含原始需求、完整源码 / 调用方 / 配置 / 规范以及原始检查结果。请使用上文的 read / prepare / run-input 流程逐个审查。这些示例不涉及模型或数据下载、GPU、真实训练、PPO / GRPO 实现或多卡证明；它们仅检验输入投递与这些特定算术问题，不代表整体检出率。材料包采集器本身仍然不会执行项目检查。

## 解释审查结果

每条已确认的问题都应包含提交与源码位置、在实际配置下可达的触发场景、后果以及最小修复方案；假设、缺失材料和未运行检查须单列。预训练审查应防止静默改变平均口径或更新时钟；后训练审查应先明确具体算法，再核对样本 / 权重 / 反馈关系。当前结果沿用原审查者的 `approve / request-changes` 合同，并在回复中保留覆盖范围与缺口；独立的外部审查意见不会发布平台评审、合并分支或授予采用权限。

继续阅读：[准备并校验精确的审查材料](materials.md) · [调用并汇总冻结的审查者](invoke-and-aggregate.md)。
