# Agent 与共享资源

[English](../../concepts/agents-and-resources.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

在 Ergora 中，Agent 是带版本的专家定义包，而不是裸模型名。将专家定义与模型后端解耦，可以让同一套工程角色复用于 Codex、Claude Code 与自定义供应商。

## 专家定义包与共享资源

每个 Agent 定义都拥有不可变的 `id`、`version` 与内容摘要，并绑定三类版本化资源：

- **说明（`instructions`）**：角色契约与输出格式约束（例如 `ergora-training-flow-analyst@1.1.4` 的 `training-flow-map` 契约）。
- **Skill（`skill`）**：包含 `SKILL.md` 及可选参考资料或脚本的领域目录。
- **上下文（`context`）**：每次调用均附加的固定背景文档（例如 `environment-change-record.md`）。

当工作流引用某个 Agent 时，Ergora 会沿根节点到叶节点完整附加全部祖先资源。

```mermaid
flowchart TD
  Root["根工作流：ergora-training-flow-map@1.1.5"] --> Res["继承工作流说明"]
  Res --> Leaf["叶节点 Agent：ergora-training-flow-analyst@1.1.4"]
  Binding["后端绑定：antigravity-cli / codex / claude-code / 自定义供应商"] --> Leaf
  Leaf --> Prompt["冻结编译提示词与 SHA-256 摘要"]
```

## 角色定义与模型后端分离

Ergora 将专家角色定义和后端 CLI 绑定分为两个独立层次。

| 层次 | 定义内容 | `demo-opt` 示例 |
|---|---|---|
| 专家 Agent | 领域角色、说明、Skill 与输出契约 | `ergora-training-flow-analyst@1.1.4`（`role: performance-analyst`） |
| 后端绑定 | CLI 可执行文件、模型 ID、推理力度与认证路径 | `antigravity-cli`（`gemini-4-neon-xhigh`、`effort: xhigh`），或通过 `--allow-provider-switch` 显式切换 |

切换后端时必须重新选择目标后端支持的模型。任一后端失败时，Ergora 不会静默回退到其他供应商。

## `demo-opt` 实操示例

`training-flow-map` 安装独立版本的 `ergora-training-flow-analyst@1.1.4`。该 Agent 负责 `performance-analyst` 角色，使用声明的 Antigravity CLI 后端。修订 Agent 时发布新版本，旧清单继续绑定原版本。

## Agent 定义不授予哪些权限

导入 Agent 或附加 Skill 不会认证 CLI、不会执行 Skill 脚本，也不会授予文件系统写权限。认证始终由各后端 CLI 自行管理，实际运行前仍须通过准入检查。

## 延伸阅读

- [Agent 定义](../definitions/agents.md)
- [共享定义资源](../definitions/resources.md)
- [配置并认证 Agent](../agents/configuration.md) · [后端选择](../agents/backends.md)
