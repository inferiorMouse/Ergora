# 检查调研来源

[English](../../improvement/research.md) · 简体中文 · [文档索引](../../README.zh-CN.md)

## 有界来源检查

默认调研层为 `{"tool":"urls"}`。它仅访问显式指定的 HTTP(S) 材料，保存原始快照 SHA 与来源，并仅在内容发生变化时提出新的候选。它只负责检查来源变更，不会自动写入模型调研结论、执行网页指令、写入活动记忆或修改 Skill。

```bash
ergora project research run my-project https://example.com/official-doc --id docs-check-r1 --max-bytes 1000000 --timeout 30
ergora project research list my-project
ergora project research show my-project docs-check-r1
ergora project research proposal my-project PROPOSAL_ID
ergora project research review my-project PROPOSAL_ID --status reviewed --revision 1 --reason '核对来源与适用版本'
ergora project research cancel my-project docs-check-r1
```

同一 ID 下的输入会被冻结；对已终止任务重复调用会直接返回原结果而不重新抓取。进程中断后，使用相同的 ID 和输入即可恢复已记录的来源，并保留累计字节与运行时间预算。上一次检查点之后无法证明的耗时会按保守口径计费，可能会耗尽剩余时间。未确认的传输会保留其剩余字节额度（`reserved_bytes`）且恢复会显式失败；如需重新抓取，请使用新的预算显式创建新任务。每个任务可指定 1–10 个来源；字节上限约束整个任务接收到的响应体总大小，且重定向响应体会立即关闭。抓取失败、超限、超时与取消均会保留状态。DNS 解析、响应头与响应体抓取均在可终止的 Linux 子进程中执行，且父进程退出时子进程也会随之终止。请求取消后，仍需检查确认后的实际终态。审阅材料不会自动采用它们；请将经你确认的摘要通过 `ergora project memory save` 保存，并以来源 URL 与快照 SHA 作为 source / revision。

默认会检查 DNS 解析结果并拒绝私有地址；重定向同样会接受相同检查。如需访问可信内网材料，请显式添加 `--allow-private`。这并非网络沙箱或 DNS 重绑定隔离；操作者必须信任来源并落实实际的网络策略。HTML 预览仅提取纯文本而不执行脚本；原始数据仅作为下载/证据文件留存。
