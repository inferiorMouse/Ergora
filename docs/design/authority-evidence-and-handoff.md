# Authority, evidence, and crash recovery

English · [简体中文](../zh-CN/design/authority-evidence-and-handoff.md) · [Documentation](../README.md) · [Design philosophy](overview.md)

The hardest bugs in autonomous engineering systems happen at boundaries: a workflow claims "all reviews passed" when zero reviewers ran, a crash occurs between saving a decision and appending the event log, a model mutates a projection file and skips an approval gate, or a reviewer leaf gets confused by parent workflow prose and tries to spawn sibling leaves.

Ergora treats authority and recovery as first-class state-machine invariants rather than afterthoughts.

## Why work never equals acceptance

In Ergora, completing execution (`status = completed`) and gaining authority to promote or execute a change are completely separate facts. Across both [ADR 0001](../architecture/decisions/0001-refactoring-foundations.md) and [ADR 0010](../architecture/decisions/0010-durable-campaign-orchestration-and-task-acceptance.md), Ergora enforces strict **fact separation**:

- **Five-fact capability honesty**: Component declaration, package installation, backend authentication, live service connectivity, and task acceptance are reported independently—declaring metadata in `components.json` never manufactures an unimplemented capability.
- **Four-fact task acceptance (`task-acceptance-contract.json`)**: Execution status, acceptance decision, named successor claim (atomic reservation preventing duplicate continuations), and owner-verified resource release are four separate facts.
- **Default non-authorizing exports**: Autopilot handoffs always stamp `execution_authorized: false`. A planning or optimization proposal never silently launches GPU training or pushes code to a repository.
- **Three-tier evidence trust boundary**:
  1. **Zero frozen material**: Fail-closed rejection; no reviewer may approve missing or unverified claims.
  2. **Operator attestation (`--evidence-file`)**: SHA-256 proves byte integrity of the files the operator submitted (`evidence_trust_level: "operator_attestation"`), which is sufficient for `proposal-readiness` review but **never** sufficient to auto-certify `measured-adoption`.
  3. **Verified measured adoption**: Requires machine-verified agreement across original candidate identity, trusted runner/quality receipts, and explicit acceptance authority.
- **Non-empty required reviewers**: Auto-acceptance checks `bool(required_reviews) and all(verdict == "approve")`. A workflow with zero reviewers or only `advisory` reviewers can never satisfy `all_reviews_approved`—preventing both the classic Python `all([]) == True` trap and advisory-only bypasses.

## Run state and owner receipts

SQLite holds the run, frozen admission bindings and timeouts, owner receipts and ordered events. A writer must match the saved `fencing_epoch` to update a run. Callbacks receive events after commit. Frozen inputs and evidence remain on disk.

```mermaid
sequenceDiagram
  participant C as Coordinator
  participant DB as SQLite WAL
  participant A as Executor
  C->>DB: Reserve original attempt, input and deadline
  C->>DB: Check epoch and commit dispatch with its event
  DB-->>C: Committed
  C->>A: Launch original attempt
  A-->>C: Return result and evidence
  C->>DB: Check epoch and record outcome
```

### Recovery after interruption

With owner receipts enabled, a prepared attempt can resume before dispatch authorization in its original clock domain. The coordinator verifies the input, remaining time and absence of native execution evidence. After authorization, recovery reconciles the saved attempt and checks cleanup. Manual acceptance must cover the original reservations of all selected leaves.

Operator decisions persist under `decision_id`. Retrying the same request fills missing events by `event_slot`. A repeated request cannot spend the decision twice, and conflicting parameters are rejected.

## Single-source receipt verification and capability predicates

Two subtle architectural antipatterns appeared during real dogfooding—and both were eliminated at the root:

### 1. Never trust cached projections for security gates

Both automatic acceptance and handoff inspection must verify original receipts. Cached verdicts and the saved custom-runner flag alone cannot establish acceptance.

Ergora extracts **one shared, acyclic receipt verifier** sitting below both `_checkpoints` and `handoff`:

- It binds the complete set of manifest reviewers (rejecting missing, extra, or duplicate leaf paths up front via unique-path checks in `bind_frozen_review_requirements` and `extract_leaves`).
- For every real persisted run, it always re-reads and verifies the frozen disk attempt inputs, output SHA-256 digests, and verdicts directly from the run store.
- In-memory unit-test `leaf_runner` callbacks are supplied exclusively through trusted in-process call context—never via a persisted JSON flag—and can never mint `owner-backed` exports.

### 2. Capability predicates instead of hardcoded preset allowlists

Hardcoding `if preset == "training-optimization"` to gate `--owner-receipts` fails the `1 -> 2 -> N` test the moment a second workflow (such as `engineering-review`) needs owner-backed auditability. Turning a 1-item allowlist into a 2-item allowlist only delays the problem.

Instead, Ergora gates owner receipts via **structural capability predicates** evaluated against the frozen manifest and runtime contract:

- Frozen deterministic read-only DAG;
- Native runner and verified Linux clock domain;
- Explicit `final_accept = {mode: "human", when: "after"}` gate;
- A handoff kind of `training-experiment` or `development-work`, selected on export. Both record `execution_authorized: false`.

Storage preflight diagnostics (`admission_clock`) report stable error codes and fixed logical labels (`home`, `autopilot`, `autopilot/runs`, `ancestor`, `clock`) with actionable remediation (`chmod 700`), deliberately withholding raw host paths, UIDs, and procfs identifiers.

## Leaf scope and receipts

Multi-leaf graph runs identify the selected leaf and its responsibility in the prepared prompt. The frozen render policy determines the exact bytes used for admission and dispatch. The resource meter attaches to the individual attempt. On recovery, an operator can compare the original prompt and result before reusing any evidence. [Rendering policy](composition-and-definitions.md)
