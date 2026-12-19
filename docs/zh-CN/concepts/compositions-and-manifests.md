# 工作流组合与冻结清单

[English](../../concepts/compositions-and-manifests.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

工作流组合将多个专家 Agent 与子工作流编排为带版本的有向无环图（DAG）。冻结清单（manifest）会在任何任务执行之前，把展开后的完整图锁定为不可变目录。

## 三类图关系

每份组合定义都由三种显式关系构成：

1. **结构继承**：父工作流将完整说明、Skill 与上下文向下传递给全部后代节点。
2. **控制依赖（`depends_on`）**：依赖边规定上游阶段完成后下游节点才能启动。
3. **命名数据端口（`inputs` 与 `outputs`）**：端口精确指明哪些上游输出喂给下游阶段。

```mermaid
flowchart LR
  Task["task"] --> Plan["plan"]
  Plan -->|"plan.result"| Execute["execute"]
  Execute -->|"execute.result"| Review["review"]
```

## 预览、冻结与核验

Ergora 不会凭预设名直接执行未经审阅的图。静态组合始终遵循三步锁定流程：

1. **预览（`ergora workflow preview`）**：结合 `grant.json` 展开全部子节点，统计实例数与材料字节数，并输出 `preview_sha256`。
2. **冻结（`ergora workflow plumbing freeze-manifest`）**：要求传入 `--preview-sha256 "$PREVIEW_SHA"`，生成包含全部固定定义与资源的完整清单目录。
3. **核验（`ergora workflow plumbing verify-manifest`）**：离线重算清单摘要，确认磁盘内容未被修改。

## `demo-opt` 实操示例

[新手入门](../getting-started.md)使用 `evidence-report` 冻结单叶 `root/author`，再把精确任务、编译后 prompt 与材料写入自包含输入目录。修改原任务文件不改变已冻结的副本。

## 静态清单与实时执行边界

冻结操作保存清单。运行叶节点或图还须按冻结的输入与授权通过准入。

## 延伸阅读

- [组合并冻结工作流](../definitions/workflows/compose.md)
- [工作流数据与执行合同](../definitions/workflows/contracts.md)
- [调用与检查冻结的工作流叶](../definitions/workflows/leaf-calls.md)
