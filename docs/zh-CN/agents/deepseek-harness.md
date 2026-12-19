# 使用 DeepSeek Harness 后端

[English](../../agents/deepseek-harness.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

## DeepSeek Harness 只读叶后端

可选适配器在独立环境中固定 SDK/runtime-bin `0.2.2rc2`；基础 Ergora 不依赖它。支持的 Linux/WSL2 入口为 `text-only` 或 `task-mcp` 模式下的 `ergora workflow plumbing check-input` / `run-input`，适用于 reviewer、experiment-planner、performance-analyst 和 kernel-tuner 角色。后两者产出文本提案，而非实际测量或 kernel 执行。此后端支持独立受限调用与已存历史观察；持久原生开发会话、原生 `ergora workflow plumbing agent run`、工作区写入和正式任务恢复尚不支持。OpenHands SDK 暂未注册。

安装器提供 uv 后，可在持久目录单独安装：

```bash
ERGORA_DSH_ENV="$HOME/.local/share/ergora-tools/deepseek-harness/0.2.2rc2/.venv"
uv venv --python 3.12 "$ERGORA_DSH_ENV"
uv pip install --python "$ERGORA_DSH_ENV/bin/python" \
  'deepseek-harness-sdk==0.2.2rc2' 'deepseek-harness-runtime-bin==0.2.2rc2'
```

在所选[Agent 定义的新版本](../definitions/agents.md#从固定原包派生新版本)中设置完整 `backend`；将解释器替换为上一步的实际绝对路径，将模型与 URL 替换为自己服务的实际值：

```json
{
  "tool": "deepseek-harness",
  "python": "/YOUR_HOME/.local/share/ergora-tools/deepseek-harness/0.2.2rc2/.venv/bin/python",
  "model": "YOUR_MODEL_ID",
  "base_url": "https://YOUR_PROVIDER/v1",
  "api_key_env": "YOUR_PROVIDER_API_KEY",
  "api": "openai-responses",
  "context_window": 131072,
  "max_tokens": 4096
}
```

`api` 显式选择 `openai-responses` 或 `openai-completions`；省略时保持 Chat Completions。请选择服务实际提供的接口，平台不会在失败后自动切换协议；task-MCP 还须兼容所选协议的工具调用及 SSE。环境变量由启动 Ergora 的 shell 提供，不在 JSON 中填入密钥。`context_window` 与 `max_tokens` 按实际模型配置，默认值不证明服务容量。包版本诊断不调用模型，也不证明认证、网关或模型质量通过。

发布新的 Agent 版本并沿父引用准备新输入，保留完整祖先材料及权限上限，然后调用：

```bash
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp
ergora workflow plumbing run-input my-project ./prepared-review --mode task-mcp --timeout 300
ergora workflow plumbing agent runs my-project
ergora workflow plumbing agent output my-project RUN_ID
```

这里使用叶定义的完整后端配置。单独传入 `--backend deepseek-harness` 不会补充所需的解释器、服务地址和凭据变量名。只含内联材料时可显式选择 `text-only`；包含 Skill 附件时使用 `task-mcp`，并按[叶调用与完整读取核验](../definitions/workflows/leaf-calls.md#核验附件完整读取)检查原回执。

默认调用使用全新原生 home/session、固定最小 profile 与生成补丁，不含原生 shell、文件、工作目录或额外 MCP 工具。task-mcp 仅暴露原 scope 冻结的只读工具集（基础为 `list`/`read`，挂载外部制品时增加 `query`，挂载只读仓库视图时增加 `grep`）。原生回执须确认实际挂载的完整清单。SDK 工具传输的请求时限为 15 秒，制品查询工作进程的时限上限为 30 秒。适配器将原生身份、完整 prompt、事件和终值保存到本次调用的 `.protocol` 目录，整体时限与停止仍由原进程所有者负责。这不提供操作系统级隔离。

必须同时核对完成状态、严格 JSON/原结果 schema 以及原 MCP 连接回执；任一原生工具错误均使本次调用失败，不隐式重试或续接会话。上游可能在插件失败或断连后仍返回 completed，因此最终文本本身不能代表成功。失败或结果未知时，须先按原 run ID 检查证据再继续，不能通过新建另一次调用冒充恢复。正式六阶段执行、持久会话和其他平台须分别满足各自支持的后端合同与验收。

对于使用 Chat Completions 且已完成的 `text-only` SDK 调用，`ergora workflow plumbing graph leaf my-project RUN_ID` 会按原始原生结果的 SHA256 和从零开始的 assistant 事件索引核对 `native_usage`。`sdk_tokens` 保留 SDK 字段名与数值，包括 SDK 同时提供 `cacheReadTokens` 和 `inputTokens` 时的分别记录。端点省略用量或显式报告零时，SDK 会发出相同的全零计数，因此两者均显示为 `zero_or_unreported`。缺少原始用量观察的历史运行省略该字段。计费与工作流总成本需另有证据。

### 读取已保存的原生历史

在 Linux/WSL2 上，可在原调用记录页选择“读取原生历史”，逐页查看保存的输入、工具结果和模型回复。读取只访问该 run 的归档，不启动 SDK、不调用模型，也不恢复会话；其他后端报告不支持。原 stdout/stderr 查看方式保持可用。

```bash
ergora workflow plumbing agent output my-project RUN_ID --native-history
# 下一页：使用上一页返回的 next_offset 和 revision
ergora workflow plumbing agent output my-project RUN_ID --native-history \
  --history-offset NEXT_OFFSET --history-revision REVISION
```

每页默认最多 65,536B，可用 `--history-limit` 在 4–65,536B 范围内调整；游标按字节计并保持 UTF-8 边界。页面仅展示当前窗口；若需完整导出，调用者可逐页保存 `native_history.content` 直至 `next_offset` 为 null。观察 revision 绑定当前文件身份与时间/大小，并非完整内容 SHA，也不证明写入者已停止。文件变化时会拒绝旧页，应“从头读取”或不带旧 revision 从零开始。仅支持原调用保存的、未压缩的 v4 单会话归档；归档缺失、ID/目录不符或未来存储代次不等同于空历史。到达归档末尾不代表成功完成，原调用状态与结果回执仍需分别核查。

### 项目原生开发会话

普通 `ergora workflow plumbing agent run` 可用明确的出生 intent 和项目修订保存项目会话。通过 `ergora workflow plumbing agent continue` 或项目总览中的“项目会话 / 运行 Agent”对话框选择原历史会话后，只需输入新 prompt 即可继续。角色、模板产物、已选 Skill、记忆与原生配置在会话创建时冻结，后续轮次沿用同一原生工作区权限。它与正式任务执行及批准相互独立。Codex 会话命令固定使用 `--no-daemon`，清理证据仅覆盖本轮实际拥有的进程子树。已确认最终回收且原生引用可用的停止轮次可接收新的明确 prompt；unknown 结果不可重放。

发起新续接时，Ergora 会将创建会话时选定的精确记忆记录与项目当前本地记忆目录核对；新 prompt 仅携带仍匹配当前有效修订的记录，并在首次持久写入前再次校验该集合。若该边界处集合变更、目录不可用或本轮时限到期，新 intent 保持未登记状态。恢复后的原生历史仍可能包含早期副本；已保存请求和按精确 intent 读回的证据保留原始输入。

当前 CLI/HTTP 输入参数、丢失回复后的精确 intent 观察和逐轮停止见[服务与项目会话操作](../operations/services.md#项目原生会话)。持久接口目前在 Linux/WSL2 上选择 Codex，不会启用其他后端的持久能力。既有单次组合结果和原生归档仍通过原 run/output 记录观察。

继续阅读：[配置与认证 Agent](configuration.md) · [调用与检查冻结的工作流叶](../definitions/workflows/leaf-calls.md)。
