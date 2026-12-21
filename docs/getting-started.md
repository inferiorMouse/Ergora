# Verify your first workflow input

English · [简体中文](zh-CN/getting-started.md) · [Documentation](README.md)

Register a disposable Git project, freeze one `evidence-report` workflow and verify the input for its report author. After installation, the walkthrough through step 4 runs locally without model credentials. The optional last step sends synthetic material to a model.

## 1. Install and check the CLI

Use Bash on Linux or WSL2 with Git, Python 3.11+, `venv` and `pip`. Skip installation if you already have the CLI. Record the source commit for reproducibility. [Offline wheels](install/linux.md) · [Native Windows](install/windows.md)

```bash
git clone https://github.com/inferiorMouse/Ergora.git
cd Ergora
git rev-parse HEAD
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
ergora --version
```

Keep one shell open. Use a temporary control home so these commands leave existing projects alone. `doctor` checks local prerequisites. Missing optional clients can wait until step 5.

```bash
export WORK_DIR="$(mktemp -d)"
export ERGORA_HOME="$WORK_DIR/ergora-home"
ergora doctor
```

## 2. Register a synthetic training file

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

Find `evidence-report` in the catalog. Save its installation receipt and read the root version from that receipt. The grant allows workspace and definition reads and gives the leaf no write, shell or network tools.

## 3. Preview and freeze the exact workflow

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

Find `root/author` in `instances` and check its `permissions`. If they match your grant, freeze that `preview_sha256` and verify the saved manifest. Expect `manifest.execution_authorized` to be `false`.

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

## 4. Prepare and verify the input

Include the source text, commit and original hashes in the task. The baseline has no timing or quality measurements. The author can read these materials in `text-only` mode.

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

**The offline walkthrough is complete** when both checks exit successfully and the `composition-admission` receipt shows your `input_digest`, `role: inspector`, `policy.mode: text-only` and `formal_execution_authorized: false`. Keep the prepared directory and digest together. No model has run.

```mermaid
flowchart LR
  P["Reviewed preview"] -->|preview_sha256| M["Frozen manifest"]
  M -->|root/author + task| I["Prepared input"]
  I -->|input_digest| A["Static admission"]
  A -. optional .-> R["Model call and original receipt"]
```

## 5. Optionally run the author and inspect its receipt

First [install and authenticate Antigravity CLI](agents/configuration.md) for the default binding. The provider receives the task and prompt. The grant limits model tools while the host retains its operating system permissions.

```bash
ergora workflow plumbing run-input demo-opt "$WORK_DIR/flow-input" \
  --input-digest "$INPUT_DIGEST" --mode text-only --timeout 120 > "$WORK_DIR/flow-run.json"
RUN_ID="$(read_receipt_field "$WORK_DIR/flow-run.json" id)"
ergora workflow plumbing graph leaf demo-opt "$RUN_ID" > "$WORK_DIR/original-run.json"
cat "$WORK_DIR/original-run.json"
```

Read `run.status` even if inspection exits successfully. For a successful run, check `input.available`, `prompt.input_compared` and `result.available`. Decode `result.document.artifacts.response` as JSON and compare `sources` with the task before using the report. [Receipt fields](reference/contracts.md) · [Troubleshooting](reference/troubleshooting.md)

![Ergora quickstart terminal session](assets/demos/quickstart-flow.svg)

## Choose your next task

- `ergora run` manages [checkpointed workflows](operations/autopilot.md).
- `ergora review` prepares [review materials for exact commits](review/materials.md).
- `ergora project` manages [registration and bindings](projects/registration.md).
- `ergora exp` helps [investigate and improve runs](improvement/workflow.md).
- `ergora workflow plumbing` exposes [individual leaf operations](definitions/workflows/leaf-calls.md).
