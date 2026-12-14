# Getting Started With Ergora

English · [简体中文](zh-CN/getting-started.md) · [Documentation](README.md)

Map a small synthetic training source file with the packaged `training-flow-map` workflow. You can install the preset, preview it, and verify the saved input offline. Running the leaf additionally requires an authenticated [Codex CLI](agents/configuration.md#install-and-authenticate-agent-clis).

## 1. Install the current source

### Prerequisites

Install Git, Python 3.11 or newer, `venv` and `pip` on Linux or WSL2. Follow the [Windows guide](install/windows.md) for native PowerShell installation. Before invoking a leaf, install and authenticate the Codex CLI separately through native login or an existing provider configuration.

### Install and record the source revision

Record `git rev-parse HEAD` to reproduce the installed preset roots and digests. Release tags can ship different preset versions from the current source.

```bash
git clone https://github.com/inferiorMouse/Ergora.git
cd Ergora
git rev-parse HEAD
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
ergora --version
ergora workflow presets
```

The catalog lists ten presets. [Choose a bundled composition](definitions/workflows/compose.md#use-bundled-domain-compositions).

The default `control` profile creates a virtual environment at `~/.local/share/ergora-app/venv`, installs the `web` extra and writes the launcher to `~/.local/bin/ergora`.

### Check the installation

Check the installed version with `ergora --version` and the catalog with `ergora workflow presets`. [Linux/WSL2 installation](install/linux.md)

## 2. Freeze a training flow map

Create an isolated control directory and a synthetic Git repository. Keep this shell open to reuse its `WORK_DIR` and `ERGORA_HOME`.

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

Install the preset and save a grant that allows workspace and definition reads with no write, shell, or network tools.

```bash
ergora workflow install-preset training-flow-map
cat > "$WORK_DIR/grant.json" <<'EOF'
{
  "schema_version": 1,
  "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []},
  "limits": {"depth": 8, "instances": 16, "concurrency": 4, "material_bytes": 262144}
}
EOF
ergora workflow preview ergora-training-flow-map 1.1.5 --grant "$WORK_DIR/grant.json" \
  > "$WORK_DIR/preview.json"
```

Read the preview to confirm `root/map` and its permissions, then freeze that exact preview.

```bash
read_receipt_field() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"
}
PREVIEW_SHA="$(read_receipt_field "$WORK_DIR/preview.json" preview_sha256)"
ergora workflow freeze-manifest ergora-training-flow-map 1.1.5 \
  --grant "$WORK_DIR/grant.json" --preview-sha256 "$PREVIEW_SHA" \
  > "$WORK_DIR/manifest-receipt.json"
MANIFEST_PATH="$(read_receipt_field "$WORK_DIR/manifest-receipt.json" path)"
ergora workflow verify-manifest "$MANIFEST_PATH"
```

### Prepare the source-bound leaf

In `text-only` mode the model receives the exact source and baseline in the task body. The synthetic baseline contains no timing or quality measurements.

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
        "performance claim. Return the typed source map when the supplied "
        "code is enough. Use the supplied exact source and baseline hashes."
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
ergora workflow prepare-from-manifest "$MANIFEST_PATH" root/map \
  --task "$WORK_DIR/task.json" --directory "$WORK_DIR/flow-input" --max-prompt-bytes 65536 \
  > "$WORK_DIR/flow-prepare.json"
INPUT_DIGEST="$(read_receipt_field "$WORK_DIR/flow-prepare.json" digest)"
ergora workflow verify-input "$WORK_DIR/flow-input"
ergora workflow check-input demo-opt "$WORK_DIR/flow-input" --input-digest "$INPUT_DIGEST" --mode text-only
```

### Run and read the saved map

With Codex authenticated, run the prepared leaf. For a custom inference provider, add `--codex-config ./inference.toml` and supply credentials through its environment references.

```bash
ergora workflow run-input demo-opt "$WORK_DIR/flow-input" \
  --input-digest "$INPUT_DIGEST" --mode text-only --timeout 120 > "$WORK_DIR/flow-run.json"
RUN_ID="$(read_receipt_field "$WORK_DIR/flow-run.json" id)"
ergora run graph leaf demo-opt "$RUN_ID" > "$WORK_DIR/original-run.json"
```

Open the original run. Check that `run.status` is `succeeded`, `input.available` and `result.available` are true, and `prompt.input_compared` is true. In `result.document.artifacts.response`, compare the `training-flow-map` result's `source_sha256` and `baseline_sha256` with the task input, then read the map and its evidence gaps. If the call fails and returns a run ID, inspect that original run.

Use the saved map to [prepare a specialist proposal](training/proposals.md) or [review a candidate](development/run-and-recover.md).

## 3. Core Capabilities: Task Input, Roles, Status, and Evidence

The first leaf demonstrates task inputs, read-only grants, frozen manifests and original run receipts.

### 3.1 Task inputs and permission grants

`$WORK_DIR/task.json` holds the source body, commit SHA and baseline hashes. `$WORK_DIR/grant.json` sets workspace and definition read permissions and caps depth, instances, concurrency and material bytes. In `text-only` mode, the frozen material enters the prompt and the project file, shell and network tools are disabled. The backend still contacts its model provider, and the host process retains its operating system permissions.

Check the expanded permissions before dispatch. [Inherited resources, permissions and static budgets](definitions/workflows/permissions.md)

### 3.2 Execution roles and authority boundaries

The flow-map leaf analyzes the supplied source. For iterative training optimization, run `ergora workflow autopilot init` to generate the default [`training-optimization-loop` config](operations/autopilot.md). For read-only screening, select the seven-leaf [`training-optimization` preset](training/specialists.md). Set `specialist_groups: [parallel-memory]` to focus on parallelism and memory.

### 3.3 Status states and verifiable evidence receipts

The commands save status and digest receipts for each step.

```text
# demo-opt proposal and first-leaf receipt chain
preview_sha256
  -> manifest digest (execution_authorized: false)
  -> leaf input_digest (pins task.json + prompt + Skills, formal_execution_authorized: false)
  -> run graph leaf (run.status: succeeded, input.available: true, result.available: true, kind: training-flow-map)
```

If the run succeeds, read the original result and compare its source and baseline hashes with the prepared task.

## 4. Key Features That Protect Real Runs

Ergora enforces the same safety rules on `demo-opt` and on production repositories.

### 4.1 Content-addressed identity and explicit confirmation

This tutorial pins exact content digests between steps so each command checks the frozen inputs that you reviewed.

- `ergora workflow freeze-manifest` requires `--preview-sha256 "$PREVIEW_SHA"`.
- This tutorial passes the optional `--input-digest "$INPUT_DIGEST"` to `check-input` and `run-input`. They check the frozen input against that digest.

Edits to the source grant or task leave the frozen copies intact. If the grant changes, preview and freeze the manifest again. Prepare a new input bundle after either change. Use the digest from each step you repeat.

### 4.2 Local console and offline operation

The control plane stores project metadata, definitions, and run receipts in `$ERGORA_HOME`. Run `ergora ui web` to open the local console against the same `demo-opt` state directory.

```bash
ergora ui web
```

If you installed without `scripts/install.sh` (for example, bare `pip install .`), install the `web` extra (`pip install '.[web]'`) before you run `ergora ui web`. `scripts/install.sh` installs `web` by default.

The console uses first-party assets with no Node build and no external CDN. Opening the console does not authenticate a model backend or start a training run. Read [Use the local console](operations/console.md) and [Diagnose and manage services](operations/services.md) for sign-in steps.

### 4.3 Separation of proposal, execution, and promotion

Ergora keeps three decisions separate so an agent message never grants approval.

1. **Proposal** uses `training-optimization` to recommend changes under read-only permissions.
2. **Execution** requires an explicit grant for the selected Job request.
3. **Adoption** requires the project owner to review the measured results and correctness checks for the exact candidate.

## 5. System Structure: Composition, Training, and Recovery

The `demo-opt` workflow shows how Ergora organizes static definitions, execution control, and recovery.

### 5.1 Composition inheritance, dependencies, and named ports

- **Structural inheritance** supplies complete parent instructions, Skills and context and narrows permissions.
- **Control dependencies** order the graph. For example, training specialist groups depend on the runtime probe.
- **Named data ports** pass exact originals. For example, the `specialists` port supplies the domain group results to synthesis and measurement review.

Read [Compose and freeze a workflow](definitions/workflows/compose.md) and [Workflow data and execution contracts](definitions/workflows/contracts.md) for custom graphs.

### 5.2 Measure a proposal in bounded rounds

Select a benchmark command, candidate and baseline for the same workload. Set the round limit and deadline, grant the tool and inspect the original Job receipts before comparing paired samples. [Bounded rounds](training/controllers.md) · [Benchmark Jobs](operations/autopilot.md)

### 5.3 Original-identity recovery and offline backup

The control home retains definitions, original run IDs and receipts. Back up external execution state and the business repository alongside it.

- **Interrupted operations**: Recover with the original recorded ID or `intent_sha256` instead of creating a duplicate run.
- **Failed leaves** retain their input and available results. Read the original run with `ergora run graph leaf PROJECT RUN_ID`.
- **Offline backups**: Stop writers first. Run `ergora ops state backup "$BACKUP/control" --offline` and `ergora ops state verify-backup "$BACKUP/control"` to back up `$ERGORA_HOME`. For full task recovery, also archive external execution `STATE`, the Temporal database, and business Git repositories from the same offline window.

```mermaid
flowchart LR
  subgraph ControlHome["Local Control Plane (ERGORA_HOME)"]
    Defs["Static Definitions + Frozen Manifests"] --> Prep["Leaf Inputs + Saved runs/ Receipts"]
    Prep --> State["SQLite State + Original Intent IDs"]
  end

  subgraph External["External Project and Runner Boundary"]
    Repo["Project Git Repo (demo-opt)"]
    Run["Trusted Runner / Real Hardware"]
  end

  State -->|"Explicit confirmation + digest"| Run
  Repo -->|"Pinned commit + workload"| Run
  Run -->|"Job handle and observations"| Audit["Check paired samples and correctness"]
  Audit -->|"Original ID reconciliation / backup"| State
```

Read [Back up and restore the local task stack](operations/backup-recovery.md) and [Ergora framework tour](architecture/framework-tour.md) for the complete system map.

## 6. Next Steps and Deep References

Choose the next guide based on your target workflow.

| Goal | Reference guide |
|---|---|
| Install offline wheels or run on native Windows | [Linux/WSL2 install](install/linux.md) · [Windows install](install/windows.md) |
| Authenticate Codex, Claude Code, or DeepSeek Harness backends | [Configure and authenticate Agents](agents/configuration.md) · [Single-leaf calls](definitions/workflows/leaf-calls.md) |
| Register a real repository with trusted checks | [Register a project](projects/registration.md) |
| Measure a specialist proposal | [Specialist selection](training/specialists.md) · [Bounded rounds](training/controllers.md) |
| Collect PR/MR review evidence or run retrospectives | [Review materials](review/materials.md) · [Improvement workflow](improvement/workflow.md) |

<details>
<summary>Historical quickstart recording</summary>

This recording captures the original five-leaf tutorial at [commit 8077f920](https://github.com/inferiorMouse/Ergora/blob/8077f92070bcb5cf2de975a42fe3bf1c0d6275ae/docs/getting-started.md).

![Ergora quickstart terminal session](assets/demos/quickstart-flow.svg)

</details>
