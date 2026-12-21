# 首次验证工作流输入

[English](../getting-started.md) · 简体中文 · [文档](../README.zh-CN.md)

登记一个临时 Git 项目，冻结一份 `evidence-report` 工作流，验证报告作者的输入。安装完成后，前四步中的本地操作无需模型凭证。只有可选的最后一步会把合成材料发送给模型。

## 1. 安装并检查 CLI

在 Linux 或 WSL2 的 Bash 中准备 Git、Python 3.11 及以上版本、`venv` 和 `pip`。已有 CLI 可跳过安装。记录源码提交，便于复现。[离线安装](install/linux.md) · [原生 Windows](install/windows.md)

```bash
git clone https://github.com/inferiorMouse/Ergora.git
cd Ergora
git rev-parse HEAD
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
ergora --version
```

在同一个终端里继续操作。临时控制主目录可将示例与现有项目隔开。`doctor` 检查本机前提条件，缺少的可选客户端可留到第五步处理。

```bash
export WORK_DIR="$(mktemp -d)"
export ERGORA_HOME="$WORK_DIR/ergora-home"
ergora doctor
```

## 2. 登记含合成训练源码的项目

```bash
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
ergora workflow presets
```

在目录中找到 `evidence-report`。保存安装回执，从中读取根工作流版本。授权允许读取工作区和定义，禁止叶节点使用写入、Shell 和网络工具。

## 3. 预览并冻结指定工作流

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
cat "$WORK_DIR/preview.json"
```

在 `instances` 中找到 `root/author`，核对它的 `permissions`。确认符合授权后，按这次的 `preview_sha256` 冻结并校验清单。`manifest.execution_authorized` 应为 `false`。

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

## 4. 装配并校验输入

在任务中提供源码正文、提交和原始摘要。基线没有计时或质量测量结果。报告作者可在 `text-only` 模式下读取这些材料。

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

**离线验证完成的标志**是两次检查均成功退出，且 `composition-admission` 回执显示本次 `input_digest`、`role: inspector`、`policy.mode: text-only` 和 `formal_execution_authorized: false`。一起保留输入目录和摘要。此时尚未调用模型。

```mermaid
flowchart LR
  P["已核对的预览"] -->|preview_sha256| M["冻结清单"]
  M -->|root/author + 任务| I["已装配的输入"]
  I -->|input_digest| A["静态准入"]
  A -. 可选 .-> R["模型调用与原始回执"]
```

## 5. 可选操作：运行报告作者并查看原始回执

使用默认绑定前先[安装并认证 Antigravity CLI](agents/configuration.md)。供应商会收到任务和提示词。授权限制模型工具，宿主进程仍有自身的操作系统权限。

```bash
ergora workflow plumbing run-input demo-opt "$WORK_DIR/flow-input" \
  --input-digest "$INPUT_DIGEST" --mode text-only --timeout 120 > "$WORK_DIR/flow-run.json"
RUN_ID="$(read_receipt_field "$WORK_DIR/flow-run.json" id)"
ergora workflow plumbing graph leaf demo-opt "$RUN_ID" > "$WORK_DIR/original-run.json"
cat "$WORK_DIR/original-run.json"
```

即使回查命令成功，也要读取 `run.status`。运行成功后核对 `input.available`、`prompt.input_compared` 和 `result.available`。将 `result.document.artifacts.response` 解析为 JSON，比对 `sources` 与任务后再使用报告。[回执字段](reference/contracts.md) · [故障排查](reference/troubleshooting.md)

![Ergora 快速上手终端示范](../assets/demos/quickstart-flow.svg)

## 选择下一项任务

- 用 `ergora run` 管理[带检查点的工作流](operations/autopilot.md)。
- 用 `ergora review` 为[指定提交准备审查材料](review/materials.md)。
- 用 `ergora project` 管理[项目登记和绑定](projects/registration.md)。
- 用 `ergora exp` [分析并改进运行](improvement/workflow.md)。
- 用 `ergora workflow plumbing` [单独调用叶节点](definitions/workflows/leaf-calls.md)。
