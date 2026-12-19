# Run ForgeKernel native candidates

English · [简体中文](../zh-CN/agents/forgekernel.md) · [Documentation](../README.md)

## ForgeKernel native candidates

```bash
bash scripts/install-agent.sh forgekernel
```

Default source is `~/.local/share/ergora-tools/forgekernel`. Installation pins its version without installing CUDA/PyTorch, logging into Claude or starting GPU work. Configure native tasks/local devices using the [official instructions](https://github.com/OpenBMB/ForgeKernel/tree/5030503d3ff71851aa34c14b9caf13ebfa9d9a78), then bind:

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

### Use the generator in a workflow

Add **Generate kernel candidate** in the Workflow editor, or declare this node in `workflow.json`.

```json
{
  "id": "generate",
  "operation": "tool",
  "capability": "kernel.generate",
  "depends_on": [],
  "inputs": {"request": {"input": "kernel-request"}}
}
```

Declare the root port `kernel-request` and supply `{"kernel-request":{"campaign_id":"CAMPAIGN_ID"}}` in the run input file. Select the original prepared campaign. Run the frozen manifest with `ergora workflow plumbing run PROJECT MANIFEST --manifest-digest SHA256 --inputs FILE --directory RUN_DIR --max-prompt-bytes 100000 --allow-tool kernel.generate`. Pass `generate.result` to a downstream reviewer or export it for the independent correctness and performance workflow. The port carries the original candidate path and SHA-256 and the campaign ID. Use `ergora workflow plumbing graph inspect` to locate the native receipt. For interrupted work, use `ergora tools native forgekernel status PROJECT CAMPAIGN_ID` to inspect the original campaign. The standalone route uses the existing local process stop mechanism and reports the native outcome as uncertain when cleanup is unconfirmed.

The project’s tools page lists native campaign IDs and status under Forge candidate sources. Use the CLI above to plan, prepare, run and inspect a campaign. Preparation freezes the candidate inputs. Verify the generated code and measurements independently before adoption.

The pinned version supports only Claude backend; Codex login cannot substitute for it. This adapter version supports local delivery only and explicitly refuses SSH delivery. Timeout/interruption may leave native child jobs; record `outcome_unknown` without claiming remote/GPU cancellation. Check native directories and stopped old jobs first. To continue, supply `--reconcile-reason 'verified reconciliation evidence'`. With uncertain creation, first use status to reconcile that ID's native directory rather than creating a replacement campaign.

Pinned-source checks cover both `src/forgekernel` and actually used `scripts`. Modified, deleted or untracked files relative to Git HEAD make doctor report `version=unsupported` and refuse operations before starting the native driver. Put custom wrappers outside the checkout. Pinned-source checks do not guarantee external Python dependencies, CLI binaries, environment or OS isolation.

Native campaigns pin the task and the hashes of models.toml, loop.toml and backends.toml. Retain the tool checkout, configuration and campaign together. Inspect the saved report, status and generated kernel before measuring the exact candidate independently.

Backend extensions implement `AgentBackend` and register in `agents/backend_adapters/registry.py`. Each implementation owns its commands, result extraction, specialized configuration and diagnostics. Public configuration schemas/capabilities remain declared only in `components.json`. `agents`, formal stages and doctor reuse those implementations; `processes` owns process monitoring/cancellation. See [current architecture](../architecture/module-map.md) for integration/call paths. New specialist definitions, template members and nested resource inheritance follow the [workflow guide](../definitions/workflows/permissions.md#complete-inheritance-and-conflicts).

[Specialist proposals](../training/proposals.md) · [Benchmark Jobs](../operations/autopilot.md)
