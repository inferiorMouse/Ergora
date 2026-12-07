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

## Hash-chained Owner Receipts and Transactional Outbox

A mutable `state.json` file is convenient for UI dashboards, but it is a weak source of truth under crashes or tampering. Ergora therefore pairs a **cryptographic commit log** with a **Transactional Outbox** for operator decisions:

```mermaid
sequenceDiagram
  participant Op as Operator / Engine
  participant Lock as Short State Lock
  participant Chain as Owner Receipts Hash Chain
  participant View as Materialized state.json & events.jsonl

  Op->>Lock: Acquire lock & verify Linux clock domain
  Op->>Chain: Write reservation step + projection (seq N+1)
  Op->>Chain: Atomically publish head.json -> step SHA-256
  Op->>View: Materialize state.json & append event slot
  Op->>Lock: Release lock
  Note over Op,View: If crash occurs after head.json commit,<br/>retrying with the same decision_id<br/>reconciles view & backfills missing event slot exactly once.
```

### How hash-chained Owner Receipts protect every transition

- **Uncommitted reservation recovery (`_owner_receipts.py`)**: Before dispatching any leaf, the coordinator writes a durable reservation step and caches its verified `history_bytes` in `PendingReservation` (eliminating redundant full-history replays under the state lock). If the process crashes before publishing `head.json`, recovery proves from the hash chain that the reservation was never committed and safely reconciles without launching duplicate attempts.
- **Torn event-log self-healing (`_events.py`)**: If a crash leaves a partial line without a trailing newline at the end of `events.jsonl`, the next append detects the missing `\n` on the pinned descriptor and prepends `\n` before writing, guaranteeing subsequent cursor reads never lose events.
- **Transactional Outbox idempotency (`decide_run`)**: When an operator submits an approval or revision decision (`decision_id`), the hashed projection stores the bounded request identity and event descriptor inside `decision_history` (without breaking outer step schemas). If writing `state.json` or appending one of the two decision events fails after the owner head commits, retrying the exact same decision repairs the view and backfills each missing `(run_id, decision_id, event_slot)` exactly once—while rejecting conflicting parameters for an already-spent `decision_id`.

## Single-source receipt verification and capability predicates

Two subtle architectural antipatterns appeared during real dogfooding—and both were eliminated at the root:

### 1. Never trust cached projections for security gates

If `auto_accept` reads cached verdicts from `run["node_states"]` while `handoff` re-reads frozen disk receipts, the two gates drift apart. Even worse, trusting a persisted `state.json["used_custom_runner"]` flag to skip disk verification would let a single edit to `state.json` bypass acceptance checks.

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
