# 权限边界与授予文件

[English](../../concepts/permissions-and-grants.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

每次组合预览与清单冻结都必须显式传入权限与预算授予文件（`schema_version: 1`）。授予文件设定硬上限，确保嵌套子节点绝不能越权提权。

## 只允许收窄的继承规则

Ergora 从操作员的 `grant.json` 经根工作流逐层向叶节点 Agent 取交集。

- 子节点可以**收窄**权限（例如去掉读取范围或关闭 Shell）。
- 子节点**绝不能放宽**超出父节点或 `grant.json` 的权限。
- 若叶节点请求了 `grant.json` 禁止的写文件、Shell 或工具网络权限，准入检查会在调用模型前直接拒绝。

```mermaid
flowchart TD
  Grant["操作员 grant.json（权限硬上限）"] --> Root["根工作流权限"]
  Root --> Child["子工作流权限"]
  Child --> Leaf["叶节点 Agent 声明权限"]
  Leaf --> Check["准入校验：policy.permission_ceilings"]
  Check -->|"未超上限"| Admit["准入通过（记录 policy.capabilities）"]
  Check -->|"超出上限"| Reject["调用前直接拒绝"]
```

## 权限字段与静态预算

在 `demo-opt` 中，`$WORK_DIR/grant.json` 将 `ergora-evidence-report` 约束在只读上限与有界静态展开内：

```json
{
  "schema_version": 1,
  "permissions": {
    "read": ["workspace", "definitions"],
    "write": [],
    "shell": false,
    "network": []
  },
  "limits": {
    "depth": 8,
    "instances": 16,
    "concurrency": 4,
    "material_bytes": 262144
  }
}
```

- **`read`**：声明允许读取的范围上限，并不自动向模型开放宿主机文件工具。
- **`write`**、**`shell`**、**`network`**：对只读提案叶显式保持为空或 `false`。
- **`limits`**：限制图嵌套深度（`depth`）、展开实例数（`instances`）、并发度（`concurrency`）与累计继承材料字节数（`material_bytes`）。

## 权限上限与运行时隔离的区别

`grant.json` 中的读取路径不会自动将宿主机文件暴露给模型。在 `text-only` 模式下，Ergora 禁用文件、Shell、Web 与 MCP 工具，因此需要把源码正文放入 `task.json`；在 Linux 或 WSL2 的 `task-mcp` 模式下，基础范围授予对已声明冻结附件的 `list` 和 `read`。挂载外部制品时增加 `query`，挂载冻结的仓库视图时增加 `grep`。原生回执必须确认实际挂载的完整工具清单。

核查 `ergora workflow plumbing check-input` 输出中的 `policy.capabilities`，它将能力清晰分为三类：

- **`enforced`**：由 CLI 参数或固定 `task-mcp` 服务强制落地的工具限制。
- **`advisory`**：仅停留在提示词或模型请求层面、无宿主机强制保证的约束。
- **`unsupported`**：当前模式或平台不支持的能力。

`text-only` 与 `task-mcp` 均不提供操作系统或网络沙箱隔离；推理 HTTP 请求、本地 stdio 子进程与控制状态写入仍在当前用户下运行。

## 延伸阅读

- [继承资源、权限与静态预算](../definitions/workflows/permissions.md)
- [调用前查看能力与权限](../definitions/workflows/leaf-calls.md#调用前查看能力与权限)
- [快速上手](../getting-started.md)
