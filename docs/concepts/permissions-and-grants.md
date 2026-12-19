# Permissions and Grants

English · [简体中文](../zh-CN/concepts/permissions-and-grants.md) · [Documentation](../README.md)

Every composition preview and manifest freeze requires an explicit permission and budget grant (`schema_version: 1`). Grants set hard upper ceilings so a nested child node can never escalate privileges.

## Narrowing-only inheritance

Ergora intersects permissions at every level from the operator's `grant.json` through the root Workflow down to each leaf Agent.

- A child node can **narrow** permissions (for example, drop a read scope or disable shell access).
- A child node can **never widen** permissions beyond its parent or `grant.json`.
- If a leaf requests write, shell, or tool-network access that `grant.json` forbids, admission refuses the graph before any model call.

```mermaid
flowchart TD
  Grant["Operator grant.json (upper ceiling)"] --> Root["Root Workflow Permissions"]
  Root --> Child["Child Workflow Permissions"]
  Child --> Leaf["Leaf Agent Requested Permissions"]
  Leaf --> Check["Admission Check: policy.permission_ceilings"]
  Check -->|"Within ceiling"| Admit["Admitted (policy.capabilities recorded)"]
  Check -->|"Exceeds ceiling"| Reject["Refused before invocation"]
```

## Permission fields and static budgets

In `demo-opt`, `$WORK_DIR/grant.json` restricts `ergora-evidence-report` to read-only ceilings and bounded static expansion:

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

- **`read`**: Names permitted read scopes as ceilings, not automatic live tools.
- **`write`**, **`shell`**, **`network`**: Explicitly empty or `false` for read-only proposal leaves.
- **`limits`**: Caps graph nesting `depth`, expanded node `instances`, parallel `concurrency`, and total inherited `material_bytes`.

## Permission ceilings vs runtime isolation

Read paths in `grant.json` do not automatically expose host files to a model. In `text-only` mode, Ergora disables file, shell, web, and MCP tools, so you pass source text inside `task.json`. In `task-mcp` mode on Linux or WSL2, the base scope grants `list` and `read` over declared frozen attachments. External artifact mounts add `query`, and a frozen repository view adds `grep`. The native receipt must confirm the exact mounted tools.

Check `policy.capabilities` in `ergora workflow plumbing check-input` output. It separates controls into three clear buckets:

- **`enforced`**: Tool restrictions enforced by the CLI flags or fixed `task-mcp` server.
- **`advisory`**: Prompt or model-level requests without host enforcement guarantees.
- **`unsupported`**: Capabilities not available in the selected mode or platform.

Neither `text-only` nor `task-mcp` provides OS or network sandboxing. Inference HTTP calls, local stdio child processes, and control-state writes still occur under the current user.

## Next reading

- [Inherited resources, permissions and static budgets](../definitions/workflows/permissions.md)
- [Inspect capabilities and permissions before invocation](../definitions/workflows/leaf-calls.md#inspect-capabilities-and-permissions-before-invocation)
- [getting started](../getting-started.md)
