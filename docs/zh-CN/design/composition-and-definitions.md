# 工作流组合与提示词渲染

[English](../../design/composition-and-definitions.md) · 简体中文 · [文档索引](../../README.zh-CN.md) · [设计哲学与第一性原理](overview.md)

## 资源、权限与依赖

工作流向叶节点传递完整的祖先指令、上下文与 Skill。子节点在授权范围内收窄权限。控制依赖决定节点何时就绪，具名端口将输入绑定到原生产者。预览与冻结将展开结果绑定到版本化资源树。软件包内含工作流预设，并提供位于 `src/ergora/data/presets/skills/` 中的共享 Skill 库。[组合与冻结](../definitions/workflows/compose.md)

## 稳定的提示词前缀

新的图和 Autopilot 运行使用 `RENDER_POLICY_V3`。根资源和共享任务上下文排在分派头与叶节点专属材料之前。已准备的输入记录分派头的字节偏移，即使提示词中含相似标题也可复现验证。历史运行沿用冻结的渲染策略。相同的起始字节可能复用供应商的 KV 前缀缓存。回执测量编译字节数及剩余容量，实际命中率、费用和延迟需要单独观测。[提示词证据](../delivery/autopilot-prompts.md)
