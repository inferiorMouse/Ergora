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

The task body depends on the selected leaf. In the [offline tutorial](../getting-started.md), `source` carries the commit, path, UTF-8 text and SHA-256 of the source bytes. `baseline` carries a parsed document and the SHA-256 of its original bytes. Empty timing samples and `NOT_EVALUATED` record missing evidence. The example is specific to this report.

Preparation copies the task bytes into the input bundle. Editing the source file later leaves that copy unchanged. Prepare again in a fresh directory to bind a different task, then use the new digest.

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
| `ergora workflow preview` | `preview_sha256`, `grant.permissions`, `instances[].path`, `instances[].permissions` | Resolved static graph before freezing |
| `ergora workflow plumbing freeze-manifest` | `path`, `digest`, `manifest.execution_authorized` | Immutable manifest pinned to `--preview-sha256` (`execution_authorized: false` for proposal presets) |
| `ergora workflow plumbing prepare-from-manifest` | `path`, `digest`, `request.prompt_bytes` | `path` names the prepared directory. It contains the original task bytes in `task.txt` and the compiled prompt in `prompt.txt`. `request.prompt_bytes` gives the compiled prompt size in bytes. |
| `ergora workflow plumbing check-input` | `kind: "composition-admission"`, `role`, `input_digest`, `policy.mode`, `formal_execution_authorized` | Static admission verification without calling a model API |
| `ergora workflow plumbing run-input` | `id`, `kind`, `status`, `role`, `binding`, `input_digest` | Read `binding.model` when specified. Use `id` for `ergora workflow plumbing graph leaf`. |
| `ergora workflow plumbing graph leaf` | `run.status`, `input.available`, `prompt.input_compared`, `result.available`, `result.document.artifacts.response` | Complete offline audit record comparing original input, prompt, and structured response |

For `root/author`, decode `result.document.artifacts.response` as JSON and verify `markdown`, `html`, `sources` and `limitations` against the original inputs.

## 4. Graph rounds, jobs and measurements

A bounded `LoopNode` has a positive `max_rounds` and can bind a named metric, comparison direction and finite target. Structured feedback contains `experiment_cards`, `falsified_constraints` and `metrics`. The original deadline and STOP fence apply across rounds.

A granted `JobRunner` submission returns a `JobHandle` for the `local` or `k8s` provider. Use the handle to observe, cancel or fetch artifacts.

For measured leaves, read `resource_meter[instance_path]` on a standalone graph receipt or `details.resource_meter` on an Autopilot `leaf_completed` event. The fields are `elapsed_wall_ms`, `prompt_bytes`, `prompt_headroom_bytes` and `round_index`. A missing historical measurement remains unknown. New graph runs use `RENDER_POLICY = 3` to place shared prompt bytes before the leaf-specific suffix.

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
