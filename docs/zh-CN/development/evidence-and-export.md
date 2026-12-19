# 验证可移交的证据包

[English](../../development/evidence-and-export.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## 离线收集与验证交接包

向原始所有者取得证据 ZIP，并通过独立渠道取得预期 SHA-256。在离线环境中检查或验证证据包：

```bash
ergora workflow plumbing handoff verify ./task-handoff.zip --sha256 EXPECTED_PACKET_SHA256
ergora workflow plumbing handoff read --help
```

验证会核对原始材料、身份与回执。批准、执行与清理均保留各自所有者所记录的结果。[已登记的候选检查](run-and-recover.md)
