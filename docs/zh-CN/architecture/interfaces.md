# CLI、HTTP 与控制台传输层

[English](../../architecture/interfaces.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 图形页面与低代码

CLI 和 HTTP 路由将请求分派给领域所有者。控制台展示返回的项目修订、摘要、原始运行 ID 与决策。随包 ES 模块及 Cytoscape 在本地运行。浏览器可以预览角色绑定和定义、展示组合并显式提交检查点决策。[控制台](../operations/console.md)

## 执行接口

使用 `ergora workflow plumbing run` 运行冻结图，通过 `ergora run` 管理带检查点的运行。叶节点完成事件包含每次尝试的 `resource_meter`。Autopilot 状态汇总为 `total_leaf_wall_ms`、`total_prompt_bytes`、`completed_leaves` 和 `round_index`。历史运行可能缺少测量值。重新打开运行时使用已保存的渲染策略和提示词字节。

通过 `ergora workflow plumbing graph` 检查或恢复原图。已登记的作业工具将本地或 Kubernetes 请求绑定到显式授权。使用 `ergora workflow plumbing candidate-check` 对已导出候选执行固定检查。[CLI 参考](../reference/cli.md)
