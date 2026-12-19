# 契约与回执格式

[English](../../reference/contracts.md) · 简体中文 · [文档目录](../../README.zh-CN.md)

Ergora 通过显式 JSON 契约与内容寻址 SHA-256 回执协调多个 Agent 与执行器。本页说明操作者在日常使用中需要编写和核验的公开输入格式与回执字段。

底层存储结构与版本演进规范请参阅 [格式契约](../architecture/contracts/formats.md) 与 [标识规则](../architecture/contracts/identities.md)。

## 1. 权限授权文件（`grant.json`）

`ergora workflow preview` 与 `ergora workflow plumbing freeze-manifest` 需要一份 `schema_version: 1` 的授权文件，用来设定权限上限与静态展开预算。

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

关键契约规则：

- `permissions.write: []`、`permissions.shell: false` 与 `permissions.network: []` 确保提案叶节点严格只读。
- 工作流中的子节点可以收窄权限，但绝不能突破父级授权上限。
- `limits` 在任何模型运行前限制静态图展开规模（`depth`、`instances`、`concurrency`、`material_bytes`）。

完整授权约束请参阅 [继承资源、权限与静态预算](../definitions/workflows/permissions.md)。

## 2. 叶节点任务输入（`task.json`）

在 `text-only` 模式（关闭文件系统工具）下运行叶节点时，`task.json` 必须携带精确的源码正文、Git 提交号与基线 SHA-256 摘要：

```json
{
  "task": "Map this synthetic source with line anchors...",
  "source": {
    "path": "train.py",
    "commit": "<40-char-git-sha>",
    "source_sha256": "<64-char-sha256>",
    "text": "<exact-source-bytes>"
  },
  "baseline": {
    "raw_sha256": "<64-char-sha256>",
    "document": {
      "kind": "synthetic-source-only-baseline",
      "entrypoint": "train.py:run_step",
      "default_batch_size": 8,
      "timing_samples": [],
      "quality_assessment": "NOT_EVALUATED"
    }
  }
}
```

改动 `task.json` 中的任意一个字节都会改变准备好的输入摘要，后续 `check-input` 与 `run-input` 会拒绝过期的 `--input-digest`。

## 3. 组合与叶节点执行回执

工作流组合中的每个阶段都会输出结构化 JSON 回执，并通过精确的 SHA-256 摘要串联到下一阶段。

```mermaid
flowchart LR
  P["preview.json（preview_sha256）"] --> M["manifest-receipt.json（digest）"]
  M --> F["flow-prepare.json（path、digest 与 request.prompt_bytes）"]
  F --> A["check-input（composition-admission）"]
  A --> R["run-input（id 与 status）"]
  R --> I["workflow plumbing graph leaf（input、prompt、result）"]
```

| 阶段命令 | 关键输出字段 | 含义 |
|---|---|---|
| `ergora workflow preview` | `preview_sha256`、`instances`、`permissions` | 冻结前展开的静态工作流图与权限 |
| `ergora workflow plumbing freeze-manifest` | `path`、`digest`、`manifest.execution_authorized` | 绑定 `--preview-sha256` 的不可变清单（提案预设为 `execution_authorized: false`） |
| `ergora workflow plumbing prepare-from-manifest` | `path`、`digest`、`request.prompt_bytes` | `path` 指向已准备的目录。`task.txt` 保存原始任务字节，`prompt.txt` 保存编译后的提示词。`request.prompt_bytes` 为该提示词的字节数。 |
| `ergora workflow plumbing check-input` | `kind: "composition-admission"`、`role`、`policy.mode`、`formal_execution_authorized` | 不联网调用模型的静态准入核验 |
| `ergora workflow plumbing run-input` | `id`、`kind`、`status`、`role`、`model`、`input_digest` | 单次叶节点调用回执（其中 `id` 传给 `ergora workflow plumbing graph leaf`） |
| `ergora workflow plumbing graph leaf` | `run.status`、`input.available`、`prompt.input_compared`、`result.available`、`result.document.artifacts.response` | 离线完整审计记录，核对原始输入、提示词与结构化输出 |

对 `root/author`，将 `result.document.artifacts.response` 解析为 JSON，对照原始输入检查 `markdown`、`html`、`sources` 和 `limitations`。

## 图轮次、作业与测量

有界 `LoopNode` 的 `max_rounds` 为正整数，可绑定具名指标、比较方向与有限目标值。结构化反馈包含 `experiment_cards`、`falsified_constraints` 和 `metrics`。原截止时间与 STOP 围栏跨轮次有效。

获准的 `JobRunner` 提交返回对应 `local` 或 `k8s` 提供方的 `JobHandle`。通过此句柄观测、取消或读取产物。叶节点回执中的 `resource_meter` 包含 `elapsed_wall_ms`、`prompt_bytes`、`prompt_headroom_bytes` 与 `round_index`。历史测量缺失时保留 null。新运行冻结 `RENDER_POLICY_V3`，将共享提示词字节置于叶节点专属后缀之前。

## 5. 配对基准测量

读取选定候选的原始作业回执。专家基准流程先核对冻结参数、测量窗口、配对样本和质量结果，再计算得分。提案交接包记录 `execution_authorized: false`。是否采用实测改动由项目负责人决定。[基准作业](../operations/autopilot.md)

## 6. 自定义快捷键（`keybindings.json`）

用户的快捷键覆盖配置存放在 `$ERGORA_HOME/keybindings.json`：

```json
{
  "schema_version": 1,
  "bindings": {
    "command.palette": "Ctrl+Shift+P"
  }
}
```

- 未知动作标识或非法 JSON 会直接抛出显式 `ValueError`，不会静默回退。
- Ergora 会拒绝符号链接形式的 `keybindings.json`，以保护本地状态目录边界。

全部 15 个可配置动作名称请参阅 [交互式 TUI、控制台快捷键与主题](../operations/tui-and-themes.md)。
