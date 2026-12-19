# Ergora Domain Glossary

English · [简体中文](zh-CN/GLOSSARY.md) · [Documentation](README.md)

> **Machine-readable source**: [`.contextive/definitions.glossary.yml`](../.contextive/definitions.glossary.yml) (Contextive LSP compatible).
> The [module map](architecture/module-map.md) identifies implementation owners for these domain terms.

## 1. Disambiguation Table (Overloaded Nouns)

Avoid bare ambiguous nouns when multiple domain meanings appear in the same spec or interface:

| Ambiguous Bare Noun | Domain Meaning | Canonical Term |
| :--- | :--- | :--- |
| `task` | Software-delivery work item with plan/approval lifecycle | **Development Task** |
| `task` | Background worker routing channel | **Task Queue** |
| `run` | Single configured agent invocation | **Agent Run** |
| `run` | Execution of a selected benchmark command | **Execution Job** |
| `session` | Persistent conversational slot for an interactive agent | **Agent Session** |
| `session` | Pool-level local GPU ownership daemon lifetime | **GPU Session** |
| `lease` | Exclusive per-job local GPU allocation inside a GPU Session | **GPU Lease** |
| `workflow` | Declarative user-authored specialist graph | **Workflow Definition** |
| `workflow` | Durable background orchestration execution | **Durable Workflow** |
| `job` | Concrete subprocess or fixed-check execution | **Execution Job** |
| `candidate` | Proposed change under review or evaluation | **Code / Training / Skill Candidate** |
| `manifest` | Immutable content-addressed descriptor | **Composition / Evaluation / Registration Manifest** |
| `intent / attempt / receipt` | Idempotent side-effect lifecycle | **Intent** (commitment) → **Attempt** (try) → **Receipt** (outcome proof) |
| `round` | One execution of the frozen workflow body under its round cap | **Autopilot Round** |

## 2. Core Operational Concepts

- **GPU Session**: Lifetime of the local cooperating GPU-pool owner coordinating admission, leases, and shutdown fences.
- **GPU Lease**: Exclusive local GPU reservation granted to one authorized consumer inside a GPU Session and reclaimed on release or exit.
- **GPU Guard**: Process-level subreaper and release monitor verifying child exit and GPU release before clearing a lease.
- **Work Unit**: Disjoint implementation slice of a Development Task assigned to one writer with explicit dependencies and verification bounds.
- **Task Contract** covers the inputs, working agreements, project constraints and acceptance requirements frozen for a task.
- **Acceptance Decision**: Authoritative verdict on a completed Work Unit or measured candidate, bound to verified evidence and distinct from execution completion.
- **Fixed Check**: Operator-pinned read-only verification check bound to a specific candidate before review or promotion.
- **Handoff Packet**: Immutable exported evidence archive carried between stages or sessions for offline inspection and replay.
- **Writeback**: Idempotent external tracker mutation (comment or label) recorded before sending and reconciled by receipt.
- **Readback**: Re-observing persisted state after a lost acknowledgement rather than issuing a duplicate start or write.
