# 已停用的预设

[English](../../delivery/retired-presets.md) · 简体中文 · [当前目录](bundled-presets.md)

七叶预设 `training-optimization` 只生成书面提案，无法执行候选。固定领域分组及其选择历史增加了宿主的筛查逻辑。实测使用 `training-optimization-loop`，盲提案使用 `training-optimization-fork`。只读筛查可将材料交给 `evidence-report`。

| 原预设 | 当前预设 | 自动驾驶启动选项 |
|---|---|---|
| `optimization-report` | `evidence-report` | `--leaf-skill root/author=ergora-optimization-report` |
| `training-flow-map` | `training-optimization-loop` | `--leaf-skill root/execute=ergora-training-flow-map` |

前者补充报告模板，后者指导规划，均不新增工具权限。优化闭环包含工作区写入节点。旧记录保留原发布版本，当前目录不提供别名或历史策略。作业基准测试使用[显式声明的工作流](../operations/autopilot.md)。
