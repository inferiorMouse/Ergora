# Contracts and Receipt Formats

English · [简体中文](../zh-CN/reference/contracts.md) · [Documentation](../README.md)

Ergora coordinates agents and runners through explicit JSON contracts and content-addressed SHA-256 receipts. This page documents the user-facing input schemas and output receipt fields that operators create and verify.

For internal storage schemas and versioning policies, read [Format schemas](../architecture/contracts/formats.md) and [Identity rules](../architecture/contracts/identities.md).

## 1. Permission Grant (`grant.json`)

`ergora workflow preview` and `ergora workflow plumbing freeze-manifest` require a `schema_version: 1` grant file that sets the upper ceiling for permissions and static graph size.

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

Key contract rules:

- `permissions.write: []`, `permissions.shell: false`, and `permissions.network: []` keep proposal leaves strictly readonly.
- Child nodes in a workflow can narrow permissions. Child nodes can never widen permissions above the parent grant.
- `limits` caps static expansion before any model runs (`depth`, `instances`, `concurrency`, `material_bytes`).

Read [Inherited resources, permissions and static budgets](../definitions/workflows/permissions.md) for all grant constraints.

## 2. Leaf Task Payload (`task.json`)

When running a leaf in `text-only` mode (with filesystem tools disabled), `task.json` supplies the exact source text, Git commit, and baseline SHA-256 hashes:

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

Changing one byte in `task.json` changes the prepared input digest. Subsequent `check-input` and `run-input` calls reject the stale `--input-digest`.

## 3. Composition and Leaf Execution Receipts

Each stage in the composition workflow emits a JSON receipt that chains into the next stage by exact SHA-256 digest.

```mermaid
flowchart LR
  P["preview.json (preview_sha256)"] --> M["manifest-receipt.json (digest)"]
  M --> F["flow-prepare.json (path, digest, request.prompt_bytes)"]
  F --> A["check-input (composition-admission)"]
  A --> R["run-input (id, status)"]
  R --> I["workflow plumbing graph leaf (input, prompt, result)"]
```

| Stage Command | Key Output Fields | Meaning |
|---|---|---|
| `ergora workflow preview` | `preview_sha256`, `instances`, `permissions` | Resolved static graph before freezing |
| `ergora workflow plumbing freeze-manifest` | `path`, `digest`, `manifest.execution_authorized` | Immutable manifest pinned to `--preview-sha256` (`execution_authorized: false` for proposal presets) |
| `ergora workflow plumbing prepare-from-manifest` | `path`, `digest`, `request.prompt_bytes` | `path` names the prepared directory. It contains the original task bytes in `task.txt` and the compiled prompt in `prompt.txt`. `request.prompt_bytes` gives the compiled prompt size in bytes. |
| `ergora workflow plumbing check-input` | `kind: "composition-admission"`, `role`, `policy.mode`, `formal_execution_authorized` | Static admission verification without calling a model API |
| `ergora workflow plumbing run-input` | `id`, `kind`, `status`, `role`, `model`, `input_digest` | Single leaf invocation receipt (`id` feeds `ergora workflow plumbing graph leaf`) |
| `ergora workflow plumbing graph leaf` | `run.status`, `input.available`, `prompt.input_compared`, `result.available`, `result.document.artifacts.response` | Complete offline audit record comparing original input, prompt, and structured response |

For `root/author`, decode `result.document.artifacts.response` as JSON and verify `markdown`, `html`, `sources` and `limitations` against the original inputs.

## Graph rounds, jobs and measurements

A bounded `LoopNode` has a positive `max_rounds` and can bind a named metric, comparison direction and finite target. Structured feedback contains `experiment_cards`, `falsified_constraints` and `metrics`. The original deadline and STOP fence apply across rounds.

A granted `JobRunner` submission returns a `JobHandle` for the `local` or `k8s` provider. Observe, cancel and fetch artifacts using this handle. In a leaf receipt, `resource_meter` includes `elapsed_wall_ms`, `prompt_bytes`, `prompt_headroom_bytes` and `round_index`. A missing historical measurement remains null. New runs freeze `RENDER_POLICY_V3` to preserve shared prompt bytes before the leaf-specific suffix.

## 5. Paired benchmark measurements

Read the original Job receipt for the selected candidate. The specialist benchmark checks the frozen parameters, measurement window, paired samples and quality result before computing the score. A proposal handoff records `execution_authorized: false`. The project owner decides whether to adopt the measured change. [Benchmark Jobs](../operations/autopilot.md)

## 6. Custom Keybindings (`keybindings.json`)

User shortcut overrides live in `$ERGORA_HOME/keybindings.json`:

```json
{
  "schema_version": 1,
  "bindings": {
    "command.palette": "Ctrl+Shift+P"
  }
}
```

- Unknown action names and invalid JSON raise an explicit `ValueError` instead of falling back silently.
- Ergora rejects symlinked `keybindings.json` files to protect local state boundaries.

Read [Interactive TUI, Console Shortcuts, and Themes](../operations/tui-and-themes.md) for the full list of 15 action names.
