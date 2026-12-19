# Ergora 新手入门

[English](../getting-started.md) · 简体中文 · [文档](../README.zh-CN.md)

使用随包的 `evidence-report` 工作流分析一份合成训练源码。安装预设、预览工作流和校验输入均可离线进行。运行叶节点还需要已完成认证的 [Antigravity CLI](agents/configuration.md#安装与认证-agent-cli)。

## 1. 安装当前源码

### 先决条件

在 Linux 或 WSL2 上安装 Git、Python 3.11 以上版本以及 `venv` 和 `pip`。使用原生 PowerShell 时，请参阅 [Windows 安装指南](install/windows.md)。显式执行叶节点前，请安装并认证预设检查员使用的 Antigravity CLI。

### 安装当前版本

固定实际提交可复现该版本的随包根与摘要。保存 `git rev-parse HEAD` 的结果；发布标签与当前源码可能提供不同的预设版本。

```bash
git clone https://github.com/inferiorMouse/Ergora.git
cd Ergora
git rev-parse HEAD
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
ergora --version
ergora workflow presets
```

以本地预设目录列出的版本为准。参阅[内置领域组合](definitions/workflows/compose.md#使用内置领域组合)。

默认 `control` 安装配置在 `~/.local/share/ergora-app/venv` 创建虚拟环境并安装 `web` 依赖，在 `~/.local/bin/ergora` 安装启动器。

### 检查安装结果

使用 `ergora --version` 和 `ergora workflow presets` 检查当前安装与目录。[Linux/WSL2 安装](install/linux.md)

## 2. 冻结训练流图工作流

创建隔离的控制目录和合成 Git 仓库。在同一终端继续操作，以便沿用 `WORK_DIR` 和 `ERGORA_HOME`。

```bash
export WORK_DIR="$(mktemp -d)"
export ERGORA_HOME="$WORK_DIR/ergora-home"
mkdir -p "$WORK_DIR/demo-repo"

cat > "$WORK_DIR/demo-repo/train.py" <<'EOF'
"""Synthetic training loop placeholder."""

def run_step(batch_size: int = 8) -> float:
    return 1.0 / max(batch_size, 1)
EOF

git -C "$WORK_DIR/demo-repo" init -q
git -C "$WORK_DIR/demo-repo" add train.py
git -C "$WORK_DIR/demo-repo" -c user.name="Demo User" -c user.email=demo@example.invalid \
  commit -qm "Add synthetic training workload"
ergora project add demo-opt --repo "$WORK_DIR/demo-repo"
```

安装预设并保存只读授权。授权允许读取工作区和定义，关闭写入、shell 与网络工具。

```bash
ergora workflow install-preset evidence-report > "$WORK_DIR/preset.json"
REPORT_VERSION="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["root"]["version"])' < "$WORK_DIR/preset.json")"
cat > "$WORK_DIR/grant.json" <<'EOF'
{
  "schema_version": 1,
  "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []},
  "limits": {"depth": 8, "instances": 16, "concurrency": 4, "material_bytes": 262144}
}
EOF
ergora workflow preview ergora-evidence-report "$REPORT_VERSION" --grant "$WORK_DIR/grant.json" \
  > "$WORK_DIR/preview.json"
```

在预览中确认 `root/author` 及其权限，再按预览的准确摘要冻结清单。

```bash
read_receipt_field() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"
}
PREVIEW_SHA="$(read_receipt_field "$WORK_DIR/preview.json" preview_sha256)"
ergora workflow plumbing freeze-manifest ergora-evidence-report "$REPORT_VERSION" \
  --grant "$WORK_DIR/grant.json" --preview-sha256 "$PREVIEW_SHA" \
  > "$WORK_DIR/manifest-receipt.json"
MANIFEST_PATH="$(read_receipt_field "$WORK_DIR/manifest-receipt.json" path)"
ergora workflow plumbing verify-manifest "$MANIFEST_PATH"
```

### 准备绑定源码的叶节点输入

`text-only` 模式通过任务正文提供完整源码和基线。示例基线没有耗时或质量实测数据。

```bash
cat > "$WORK_DIR/source-only-baseline.json" <<'EOF'
{
  "kind": "synthetic-source-only-baseline",
  "entrypoint": "train.py:run_step",
  "default_batch_size": 8,
  "timing_samples": [],
  "quality_assessment": "NOT_EVALUATED"
}
EOF
```

```bash
python3 - "$WORK_DIR" <<'PY'
import hashlib, json, subprocess, sys
from pathlib import Path

work = Path(sys.argv[1])
src_path = work / "demo-repo" / "train.py"
base_path = work / "source-only-baseline.json"
src_bytes = src_path.read_bytes()
base_bytes = base_path.read_bytes()
commit = subprocess.check_output(
    ["git", "-C", str(work / "demo-repo"), "rev-parse", "HEAD"], text=True
).strip()

task = {
    "task": (
        "Map this synthetic source with line anchors. Record dependencies, "
        "unmeasured facts and the baseline fields to measure before a "
        "performance claim. Cite the supplied exact source and baseline hashes "
        "in the report's sources."
    ),
    "source": {
        "path": "train.py",
        "commit": commit,
        "source_sha256": hashlib.sha256(src_bytes).hexdigest(),
        "text": src_bytes.decode("utf-8"),
    },
    "baseline": {
        "raw_sha256": hashlib.sha256(base_bytes).hexdigest(),
        "document": json.loads(base_bytes.decode("utf-8")),
    },
}
(work / "task.json").write_text(json.dumps(task, indent=2) + "\n", encoding="utf-8")
PY
```

```bash
ergora workflow plumbing prepare-from-manifest "$MANIFEST_PATH" root/author \
  --task "$WORK_DIR/task.json" --directory "$WORK_DIR/flow-input" --max-prompt-bytes 65536 \
  > "$WORK_DIR/flow-prepare.json"
INPUT_DIGEST="$(read_receipt_field "$WORK_DIR/flow-prepare.json" digest)"
ergora workflow plumbing verify-input "$WORK_DIR/flow-input"
ergora workflow plumbing check-input demo-opt "$WORK_DIR/flow-input" --input-digest "$INPUT_DIGEST" --mode text-only
```

### 运行叶节点并读取保存的流图

完成 Antigravity CLI 认证后，运行已准备的检查员叶节点。

```bash
ergora workflow plumbing run-input demo-opt "$WORK_DIR/flow-input" \
  --input-digest "$INPUT_DIGEST" --mode text-only --timeout 120 > "$WORK_DIR/flow-run.json"
RUN_ID="$(read_receipt_field "$WORK_DIR/flow-run.json" id)"
ergora workflow plumbing graph leaf demo-opt "$RUN_ID" > "$WORK_DIR/original-run.json"
```

检查 `run.status` 为 `succeeded`，且 `input.available`、`result.available`、`prompt.input_compared` 均为 true。将 `result.document.artifacts.response` 解析为 JSON。核对 `sources` 中的标识与原任务是否一致，再阅读 `markdown` 和 `limitations`。

使用已保存的流图[准备专家提案](training/proposals.md)，或[审查候选](development/run-and-recover.md)。

## 3. 核心功能：任务输入、运行角色、状态与证据

上述示例展示了任务正文、只读授权、冻结清单及原运行回执。

### 3.1 任务输入与权限授予

`$WORK_DIR/task.json` 提供源码正文、提交 SHA 与基线摘要。`$WORK_DIR/grant.json` 固定工作区与定义的只读权限，以及深度、实例、并发与材料字节上限。`text-only` 将冻结材料放入 prompt，关闭项目文件、shell 与网络工具。后端仍连接其模型提供方，宿主进程仍保留操作系统权限。

调度前检查展开后的权限。[继承资源、权限与静态预算](definitions/workflows/permissions.md)

### 3.2 运行角色与权限边界

迭代训练优化时，使用干净工作区与 `training-optimization-loop`。执行节点已包含 `ergora-training-flow-map`，用于分析源码与状态生命周期。

### 3.3 状态与可核验的证据回执

这些命令保存每一步的状态和摘要回执。

```text
# demo-opt 提案与首叶执行回执链
preview_sha256
  -> manifest digest (execution_authorized: false)
  -> leaf input_digest (pins task.json + prompt + Skills, formal_execution_authorized: false)
  -> workflow plumbing graph leaf (run.status: succeeded, input.available: true, result.available: true)
```

若运行成功，请核对原结果中的源码及基线摘要。

## 4. 保护真实运行的核心特性

Ergora 在 `demo-opt` 与真实生产仓库上执行相同的安全规则。

### 4.1 内容寻址身份与显式确认

本教程在各步骤之间锁定精确的内容摘要，使每条命令都校验你审查过的冻结输入。

- `ergora workflow plumbing freeze-manifest` 要求传入 `--preview-sha256 "$PREVIEW_SHA"`。
- 本教程为 `check-input` 和 `run-input` 传入可选参数 `--input-digest "$INPUT_DIGEST"`。两条命令用该摘要校验冻结输入。

编辑源授权文件或任务文件后，冻结副本仍可读取。授权变化时，重新预览并冻结清单。任一源文件变化后，都要重新准备输入包。使用每个重跑步骤返回的摘要。

### 4.2 本地控制台与离线运行

控制平面将项目元数据、定义与运行回执保存在 `$ERGORA_HOME`。运行 `ergora ui web` 即可针对同一个 `demo-opt` 状态目录打开本地控制台。

```bash
ergora ui web
```

如果你未通过 `scripts/install.sh` 安装（例如裸装 `pip install .`），运行 `ergora ui web` 前需先安装 `web` 扩展（`pip install '.[web]'`）；`scripts/install.sh` 默认已包含 `web`。

控制台全部使用一等本地资源，无需 Node 构建，也不访问外部 CDN。打开控制台不会认证模型后端，也不会启动训练运行。登录步骤见[使用本地控制台](operations/console.md)。

### 4.3 提案、执行与采用分离

Ergora 将三类决定彼此隔离，因此任何 Agent 消息都不会自动授予批准。

1. **提案**使用只读的 `evidence-report` 汇总所提供的证据。
2. **执行**需要为选定的作业请求显式授权。
3. **采用**需要项目负责人核对该候选的实测结果与正确性检查。

## 5. 系统结构：组合、训练与恢复

`demo-opt` 工作流展示了 Ergora 如何组织静态定义、执行控制与故障恢复。

### 5.1 组合继承、依赖与命名端口

1. 结构祖先向每个后代提供完整指令、Skill 和上下文，权限下行收窄。
- **控制依赖**规定执行顺序。执行节点等待规划节点完成。
- **命名数据端口**传递原始结果。审查节点接收执行结果。

参阅[组合与冻结工作流](definitions/workflows/compose.md)及[工作流数据与执行合同](definitions/workflows/contracts.md)。

### 5.2 在有界轮次中测量提案

选择基准命令以及用于相同负载的候选和基线。设置轮数上限和截止时间，授权工具，读取原作业回执后再比较配对样本。[有界轮次](training/controllers.md) · [基准作业](operations/autopilot.md)

### 5.3 原身份恢复与离线备份

控制目录保留定义、原始运行标识与回执。备份时同时保留外部执行状态和业务仓库。

- **中断恢复**：使用原记录 ID 或 `intent_sha256` 恢复，而不是另起重复运行。
- **失败的叶节点**保留其输入和可用结果。使用 `ergora workflow plumbing graph leaf PROJECT RUN_ID` 读取原始运行。
- **离线备份**：先停止所有写入方，再运行 `ergora ops state backup "$BACKUP/control" --offline` 与 `ergora ops state verify-backup "$BACKUP/control"` 备份 `$ERGORA_HOME`。要[恢复完整任务](operations/backup-recovery.md)，须在同一离线窗口内一并归档外部执行配置 `CONFIG`、状态 `STATE`、执行环境和业务 Git 仓库。

```mermaid
flowchart LR
  subgraph ControlHome["本地控制平面（ERGORA_HOME）"]
    Defs["静态定义与冻结 manifest"] --> Prep["叶输入与保存的 runs/ 回执"]
    Prep --> State["SQLite 状态与原始意图 ID"]
  end

  subgraph External["外部项目与运行器边界"]
    Repo["项目 Git 仓库（demo-opt）"]
    Run["可信运行器 / 真实硬件"]
  end

  State -->|"显式确认与精确摘要"| Run
  Repo -->|"固定提交与工作负载"| Run
  Run -->|"作业句柄与观测"| Audit["检查配对样本和正确性"]
  Audit -->|"原身份对账与离线备份"| State
```

完整系统结构见[备份与恢复本地任务栈](operations/backup-recovery.md)与[框架结构图与运行路径](architecture/framework-tour.md)。

## 6. 下一步与深层参考

按你的下一步目标进入对应参考指南。

| 目标 | 参考指南 |
|---|---|
| 准备离线 wheel 或在原生 Windows 上运行 | [Linux/WSL2 安装](install/linux.md) · [Windows 安装](install/windows.md) |
| 认证 Codex、Claude Code 或 DeepSeek Harness 后端 | [配置并认证 Agent](agents/configuration.md) · [单叶调用手册](definitions/workflows/leaf-calls.md) |
| 登记真实仓库与可信检查 | [登记项目](projects/registration.md) |
| 测量专家提案 | [专家选择](training/specialists.md) · [有界轮次](training/controllers.md) |
| 采集 PR/MR 审查证据或执行复盘改进 | [审查材料](review/materials.md) · [改进工作流](improvement/workflow.md) |

<details>
<summary>证据报告清单示例</summary>

下图摘录当前命令输出。[早期五叶教程](https://github.com/inferiorMouse/Ergora/blob/8077f92070bcb5cf2de975a42fe3bf1c0d6275ae/docs/getting-started.md)保留原始流程。

![Ergora 快速上手终端示范](../assets/demos/quickstart-flow.svg)

</details>
