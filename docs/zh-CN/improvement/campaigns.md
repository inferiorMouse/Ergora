# 图决策与持久等待

[English](../../improvement/campaigns.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

使用 `ergora workflow plumbing run` 执行一份冻结的图，或使用 `ergora run start` 运行带检查点的工作流。每个已授权工具沿用原操作标识。结果未确认时，后续执行前需要核对原操作。

任务合同把决策绑定到原始证据、必需工作单元、后继任务和资源释放。启动前检查停止、授权撤回、过期与暂停。签名的 GitHub Actions 通知可触发对所选作业的重新读取，最终验收仍需核对原始证据。

本地轮次从已提交的检查点继续，无需调度服务。在线核验原始回执需另装可选 SDK 并连接原服务。

使用 `ergora workflow plumbing graph receipts PROJECT ID --online` 核对原运行并读取历史。通过 `ergora workflow plumbing graph recheck-notice PROJECT ID PAYLOAD --signature SIGNATURE` 验证已签名的来源，并在原授权窗口内重新读取选定作业。

[配置有界轮次](../training/controllers.md) · [原活动操作指南](https://github.com/inferiorMouse/Ergora/blob/24188dbd/docs/zh-CN/improvement/campaigns.md)
