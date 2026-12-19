# 运行 ForgeKernel 原生候选

[English](../../agents/forgekernel.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## ForgeKernel 原生候选

```bash
bash scripts/install-agent.sh forgekernel
```

默认源码路径为 `~/.local/share/ergora-tools/forgekernel`。安装会固定其版本，不安装 CUDA/PyTorch、不登录 Claude、也不启动 GPU 工作。按[官方说明](https://github.com/OpenBMB/ForgeKernel/tree/5030503d3ff71851aa34c14b9caf13ebfa9d9a78)配置原生任务与本地设备后绑定：

```json
{
  "tool": "forgekernel",
  "checkout": "/YOUR_HOME/.local/share/ergora-tools/forgekernel",
  "python": "/YOUR_HOME/.local/share/ergora-tools/forgekernel/.venv/bin/python",
  "task": "/YOUR_HOME/projects/my-project/kernel-task"
}
```

```bash
ergora project bind my-project kernel --binding kernel.json --revision CURRENT_REVISION
ergora tools native forgekernel plan my-project
ergora tools native forgekernel prepare my-project
ergora tools native forgekernel list my-project
ergora tools native forgekernel status my-project CAMPAIGN_ID
ergora tools native forgekernel run my-project CAMPAIGN_ID --timeout 3600
```

### 在工作流中生成候选

在 Workflow 编辑器增加 **生成内核候选**，或在 `workflow.json` 中声明工具节点。

```json
{
  "id": "generate",
  "operation": "tool",
  "capability": "kernel.generate",
  "depends_on": [],
  "inputs": {"request": {"input": "kernel-request"}}
}
```

声明根端口 `kernel-request`，并在输入文件写入 `{"kernel-request":{"campaign_id":"CAMPAIGN_ID"}}`。选择已准备的原 Campaign，并用 `ergora workflow plumbing run PROJECT MANIFEST --manifest-digest SHA256 --inputs FILE --directory RUN_DIR --max-prompt-bytes 100000 --allow-tool kernel.generate` 启动。下游审查可读取 `generate.result` 的候选路径、SHA-256 和 Campaign ID。导出该候选后，通过独立的正确性和性能流程验证。用 `ergora workflow plumbing graph inspect` 找到原回执。运行中断时，使用 `ergora tools native forgekernel status PROJECT CAMPAIGN_ID` 核对原 Campaign。节点沿用本地进程停止机制，清理未确认时显示原运行结果不确定。

项目的工具页在“Forge 候选来源”中列出原生 campaign 标识与状态。使用上述 CLI 规划、准备、运行并检查 campaign。准备步骤冻结候选输入。采用前须独立验证生成的代码和测量结果。

固定版本仅支持 Claude 后端，Codex 登录不能替代。本适配器版本仅支持本地交付，显式拒绝 SSH 交付。超时或中断可能遗留原生子作业，记录为 `outcome_unknown`，不宣称远端或 GPU 已取消。应先核对原生目录及旧作业是否停止；需要继续时，提供 `--reconcile-reason '实际核对依据'`（页面也有对应输入）。若创建结果不确定，须先通过 status 从该 ID 的原生目录对账，而非创建替代 campaign。

固定源码检查同时覆盖 `src/forgekernel` 与实际使用的 `scripts`。相对 Git HEAD 存在修改、删除或未跟踪文件时，doctor 会报告 `version=unsupported`，并在启动原生驱动前拒绝操作。自定义包装脚本请放在 checkout 目录之外。固定源码检查不保证外部 Python 依赖、CLI 二进制、环境或操作系统隔离。

原生 campaign 固定任务及 models.toml、loop.toml、backends.toml 的摘要。一起保留工具源码、配置和 campaign。先核对保存的报告、状态和生成的内核，再独立测量确切候选。

后端扩展实现共享的 `AgentBackend` 合同，并在 `agents/backend_adapters/registry.py` 中注册。各实现负责自身命令、结果提取、专用配置与诊断；公开配置 schema 与能力仍只在 `components.json` 中声明。`agents`、正式阶段与 doctor 复用这些实现，`processes` 负责进程监控与取消。集成与调用路径见[源码所有权地图](../architecture/module-map.md)。新增专长定义、模板成员与嵌套资源继承遵循[继承与权限指南](../definitions/workflows/permissions.md#完整继承与冲突)。

[专家提案](../training/proposals.md) · [基准作业](../operations/autopilot.md)
