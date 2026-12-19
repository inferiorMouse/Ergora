# Workflow data and execution contracts

English · [简体中文](../../zh-CN/definitions/workflows/contracts.md) · [Documentation](../../README.md)

## Structural inheritance, control dependencies and named data

Template “parent/child” relationships are versioned data relationships, and specialist Agents are independent complete definition packages; no Python subclass is needed per expert. The same exact definition can be instantiated multiple times; complete instance paths distinguish permissions, material sources, concurrency counts, backend selection and sessions.

|Relationship|Meaning|Existing rules|
|---|---|---|
|Structural parent/child|Workflow nests Workflow or Agent instances|Each leaf accumulates declared Skills / instructions / context from all structural ancestors, then its own materials; it does not read private materials of siblings or control predecessors|
|Control dependency|`depends_on` determines runnable order; explicit all-join waits for listed branches|Static bounded DAG rejects cycles; formal stages execute only supported projections, without canvas rescheduling|
|Named data|Inputs bind to parent inputs or outputs of declared dependencies|Ports create neither inheritance nor permissions; actual values are delivered after original producer receipt and declared-artifact verification|

Each Workflow's permissions are constrained by its structural parent and the operator's explicit grant; each Agent node is further constrained by its Workflow. Writes are permitted only within declared workspace scope. If a narrower read scope makes inherited material unreadable, compilation refuses rather than dropping ancestors' material and continuing. Identical material bytes may be deduplicated, but all logical IDs and sources remain; identical IDs with different content, or identical Skill load names with different trees, are rejected.

Adding resources still requires access along the complete parent chain; permission elevation requires publishing new exact versions of the necessary parents and children and updating references, root last, without bypassing parents. Ordinary package attachments do not enter scope merely by being packaged. Limits include each ancestor instance's material budget and concurrency quota; overflow is explicitly rejected rather than truncated and called complete inheritance. Complete definitions / admission and actual page-by-page model reading are different evidence; the latter requires original `list/read` replies.

## Definitions and data flow

The package entry point is `workflow.json`; see [workflow schema](../../../src/ergora/data/schemas/workflow-definition.json). Only JSON is accepted, with an optional UTF-8 BOM; duplicate JSON keys and unknown fields are refused. Package trees and resources follow the [Agent package](../resources.md#resource-and-storage-boundaries) contract for digests, paths, sizes, directory limits and same-platform recovery.

|Field|Consumer and meaning|
|---|---|
|`schema_version`, `id`, `version`, `description`|Version-library and CLI display; format version is strictly integer `1`, IDs use lowercase kebab case, versions have three exact numeric parts, with no implicit latest.|
|`resources`|Ordered local instructions/context/Skills; may be empty. Reuses Agent resource formats and complete digest checks.|
|`inputs`|Array of input-port names; mappings are checked statically, and formal `dag` projects the root task or completed predecessors' named outputs using frozen bindings.|
|`outputs`|Output port → source binding, from this workflow's inputs or local nodes' outputs.|
|`nodes`|Agent references, Workflow references, all-join, and standalone `verify-evidence`, `verify-fixed-check`, `tool`, and `choose-agent` operations determine instances and the local graph.|
|`permissions`|This workflow's request/child ceilings; checked along the complete structural ancestor chain and against the project grant.|
|`limits`|This subtree's depth, instance, concurrency and complete static-material ceilings; root/project totals cover every subtree.|

Agent/Workflow references require `kind`, `id`, `version` and `digest`. `digest` identifies the entire package tree and is available from `check/import/show`; it is not a single JSON file's SHA. Each node has a unique local `id` and explicit `depends_on`. Agent nodes also have `role`, `permissions` and exactly one `task` input; their result port is fixed as `result`, and the target Agent must support the role. Workflow-node inputs/outputs are declared by the exact target version.

`{"input":"task"}` passes the complete value of a workflow input. `{"node":"implement","output":"result"}` passes one complete named output from a direct dependency. A reference does not implicitly add a dependency. Port values are opaque data consumed at execution time. Static checks resolve the references before execution.

In a standalone Workflow, an Agent or subworkflow input can assemble one object with `{"fields":{"request":{"input":"task"},"analysis":{"node":"analyze","output":"result"}}}`. Each field uses one ordinary binding. Field names are unique, use the port-name syntax, and number from 1 to 32. Declare all referenced predecessor nodes in `depends_on`. The graph assembles the object from the original inputs and completed outputs, then applies the complete input and prompt limits before reserving the dependent Agent. Named-field bindings are supported by the standalone graph route. For a prepared single-leaf call, the caller supplies the entire task.

`{"id":"gather","join":"all","depends_on":["structure","correctness","test-value"]}` declares a join whose intended `result` output is a map of every dependency branch's complete named outputs. A join is a data barrier waiting for all listed branches. Formal read-only parallel review requires the root output to point to an explicit all-join covering every leaf; the original trusted runner checks each required branch's candidate, session and receipt before producing an aggregate reference. Static all-join alone is neither majority voting nor human approval.

## Original fixed verification evidence

Use `operation: "verify-evidence"` in a Workflow definition (`schema_version: 1`) and execute it through the standalone graph route. The compiler records the instance as kind `verify-evidence`. Its `source` binding must trace through Workflow input ports to an explicitly supplied root input. This applies to nested workflows as well as the root. The fragment below exposes the operation's fixed `result` port as a Workflow output.

```json
{
  "schema_version": 1,
  "inputs": ["source"],
  "outputs": {"evidence": {"node": "verify", "output": "result"}},
  "nodes": [
    {
      "id": "verify",
      "depends_on": [],
      "operation": "verify-evidence",
      "inputs": {"source": {"input": "source"}}
    }
  ]
}
```

The locator binds the original `task_id`, `run_id`, `event_id`, `candidate_sha` and `receipt_sha256`. The native reader revalidates the exact successful fixed-verify job against the original history and complete check-results and process records. Missing or mismatched evidence fails the node. A successful read returns the locator, original project and project revision, `check_results_sha256`, `fixed_check_ids` and `status: validated`. The read leaves check execution, approval, release and changes to the original task with their existing formal owners. [Standalone graph input and runtime requirements](compose.md#read-original-fixed-verification-evidence)

## Conditional Agent routing

A Workflow `choose-agent` node takes its `source` from the `result` of its sole dependency, a sibling analyzer Agent. Declare one to eight distinct sibling Agent IDs in `branches`, in order. Each branch depends directly on the selector and can use unconditional inputs. Each analyzer supplies one selector, and each branch belongs to one selector. The original analyzer reply includes required `artifacts.route`, a string enum of those local IDs plus the reserved `none` for an explicit no-follow-up decision. The existing Agent runner validates and saves the original result. A missing or invalid route fails the graph before any branch dispatch.

The selector returns the chosen local ID or `none` in its `result`. An all-join waits for the selected path and records skipped branches.

Each `run.json` entry in `route_decisions` binds the selector decision to the analyzer's exact source instance, original run ID, input digest and result digest. It records eligible and skipped full instance paths in declaration order and the chosen path or null. Use the saved analyzer run ID with `ergora workflow plumbing graph leaf` to read the original input and reply.

## Static required and advisory review declarations

An Agent node with `role: reviewer` in `WorkflowDefinition` (`schema_version: 1`) may optionally declare `review_requirement: required` or `advisory`. This is a workflow-instance responsibility; the same specialist may have different responsibilities at different nodes. AgentDefinition also uses strictly integer `schema_version: 1`. Other roles, subworkflow references and joins do not accept this field. To change a nested review leaf's responsibility, save a new child-definition version and update exact references along the parent chain. Permission, Skill and context inheritance rules remain unchanged.

For example, [review-requirements](../../../examples/composition/review-requirements/workflow.json) makes structure review required and test-value review advisory:

```bash
ergora workflow plumbing check examples/composition/review-requirements
ergora workflow import examples/composition/review-requirements
ergora workflow preview review-requirements 1.0.0 --grant examples/composition/preview-grant.json
ergora workflow plumbing prepare-manifest review-requirements 1.0.0 --grant examples/composition/preview-grant.json --directory ./review-requirements-manifest
```

First import the structure reviewer and test-value reviewer using the [workflow composition example](compose.md#run-the-example). Preview displays each leaf's declaration on `composition-preview` (`schema_version: 1`), and complete bundles/backups preserve the original identity.

Formal development supports this composition; see [workflow composition](compose.md). It must contain at least one required reviewer, and every required and advisory branch must finish. The selected output must point to an explicit all-join covering every member, including a single reviewer. Only after checking the same candidate, independent sessions, complete artifacts and actual model opinions does the trusted runner allow an advisory `request-changes` into the join with its original findings. Its original receipt remains `FAILED`, and the join records responsibility and opinion. Required requests for changes, runtime failure, missing output, timeout, contract violations and unconfirmed cleanup still block progress. Independent `run-input` calls only the selected leaf; it neither aggregates the workflow nor produces formal approval.

Earlier Development Task contracts and their candidate-bound evidence remain with the [original executor documentation](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/definitions/workflows/contracts.md).
