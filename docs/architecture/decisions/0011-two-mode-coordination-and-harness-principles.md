# ADR 0011: Two-Mode Coordination, Parallelism Boundaries, and Guidance-First Harness Principles

English · [简体中文](../../zh-CN/architecture/decisions/0011-two-mode-coordination-and-harness-principles.md) · [Documentation](../../README.md)

- **Status**: Accepted
- **Date**: 2026-12-17

This record captures the governing architectural principles, parallelism rules, anti-scar discipline, and abstracted empirical lessons that guide ongoing Ergora development and template design.

## Context

Field experience across long-horizon distributed training optimization campaigns, large multi-file code reviews, autonomous refactoring, and meta-workflow evaluation surfaced two opposing failure modes:

1. **Bureaucratic framework overhead destroys exploratory tasks.** Forcing exploratory optimization or debugging through rigid turn-by-turn pipelines (for example, read-only planner -> single-lever executor -> serial reviewer per probe) spent roughly a third of wall-clock time on handoff ceremonies, broke working-memory continuity, let handless planners miscalculate hardware memory envelopes, and caused host-level procedural rules (such as compulsory exhaustive re-reads of static attachments) to terminate otherwise valid work.
2. **Unassisted single-agent exploration suffers from tunnel vision, confirmation bias, and weak custody.** Single persistent agents without external structure repeatedly fixated on minor local tweaks after an initial gain, missed recurring silent runtime fallback warnings documented in sibling projects, could not blind-review their own hypotheses, and struggled to preserve clean candidate lineage, fast failure aborts, and tamper-evident evaluation records across crashes or long asynchronous jobs.

Treating Ergora as strictly a "top-down pipeline framework" or strictly a "passive CLI tool" creates a false dichotomy. Different task archetypes have opposite information-theoretic requirements.

## Decision

### 1. One Trusted Core + Two Coordination Modes

Organize Ergora around **one shared deterministic infrastructure core** serving **two distinct coordination modes** matched to task physics:

- **Shared Trusted Core (Layer 0 — Ergora's irreducible moat)**:
  - Clean workspace, candidate commit, and rollback custody (including durable Git references and clean-tree verification).
  - Pre-send external-effect reservation, crash-recoverable operation identities, independent host-owned measurement collectors, sandboxed pinned verifiers, and fast-fail watchdogs for expensive remote jobs.
  - Externalized durable memory stored independently of model compaction summaries: immutable experiment receipts in content-addressed blob storage, queryable multi-round evidence catalogs, and curated cross-project advisory case libraries.
  - Live host capability and storage-tier discovery (available CLIs, profilers, local scratch vs. network filesystems) frozen at admission for reproducible cold replay.
- **Mode A — Strict Top-Down Isolated Multi-Agent Coordination** *(code review, blind verification, adversarial design council, counterfactual evaluation)*:
  - **Isolation is the product.** Ergora owns the graph, seals frozen inputs, strips author persuasion narratives, rotates heterogeneous model families, enforces machine-parsed output schemas, and requires repository- or receipt-proven evidence for blocking defects (distinguishing local/receipt-provable facts from external runtime assumptions).
  - Enforce **producer-assigned evidence provenance** (`host_observation`, `writer_submission`, `writer_commentary`) filtered before rendering indexes, previews, or grants. Initial blind judgment sees host observations plus only an opaque inventory of writer-submitted raw artifacts; optional supplemental inspection is explicit and auditable, and untrusted writer submissions never certify performance or erase blockers without independent verification.
- **Mode B — Persistent-Actor Milestone Sprint with Guardrails and On-Demand Mode-A Escalation** *(optimization, deep troubleshooting, multi-step development)*:
  - **Decouple three lifecycles**: the *experiment/measurement lifecycle*, the *model-session lifecycle*, and the *review lifecycle*.
  - Keep working memory unbroken across cheap local probes (profiling, warning scans, local sizing/correctness checks, edits, local reverts) inside a long-horizon sprint.
  - Reserve each expensive external trial before submission with immutable receipt storage and dedicated candidate refs so crash recovery never duplicates costly jobs and cohort-scoped stagnation observes comparable trials directly.
  - **Skip serial review on non-promoting exploration sprints** (unchanged incumbent, no held challenge, not final delivery); enforce **mandatory Mode-A blind review** strictly at incumbent promotion, held-challenge regrade, and final delivery.
  - On cohort-scoped stagnation (separating comparable performance non-improvements from hardware memory walls, numerical rejections, and infrastructure failures), emit an idempotent advisory pointing to an isolated heterogeneous **Mode-A council** rather than forcing a mechanical reset or arbitrary round cap.

### 2. The Five-Tier Serial-to-Parallel Spectrum (Topology Rules for Workflow Authoring)

Parallelism is governed by **causal dependence, mutable-state contention, epistemic isolation requirements, and fan-in synthesis cost**, never by task size alone. When authoring or forging workflows, classify every edge or decomposition along five concrete tiers:

| Tier | Deciding physical criterion | Canonical examples | Topology rule |
|---|---|---|---|
| **1. Must Be Serial** *(Hard causal / M3 wall)* | Downstream physically requires upstream output, branches share mutable core state/resources, or an M3 privilege wall separates stages (e.g., networked read-only research -> frozen spec -> offline mutable writer). | Edit -> host snapshot -> sandboxed verifier -> blind promotion review; networked research -> offline authoring; overlapping core-file branches. | Explicit `depends_on` edges with frozen artifacts/digests between stages. |
| **2. Prefer Serial** *(Stateful deep exploration)* | Step `t+1` depends strongly on local empirical observations from step `t`; unbroken working memory dominates wall-clock savings (splitting causes heavy reorientation and quality loss). | Single-track GPU optimization (profile -> edit -> local probe -> adjust); deep root-cause debugging; tightly coupled refactoring. | **Collapse into one Mode-B persistent leaf**; never split exploratory craft into cold-restart relays by job title. |
| **3. Flexible** *(Serial or parallel by scale)* | Weak coupling with shared context; splitting incurs cold-start and fan-in tax while serializing costs wall-clock time. Worth splitting only when standalone work clearly exceeds cold-start + integration overhead (~3–5x). | Medium multi-module edits; small vs. large review diffs; lightweight multi-topic literature scans. | **Default simple (merged / fewer leaves)**; switch to parallel only above empirical size/latency thresholds or when counterfactual `S` vs. `P` evaluation proves net gain. |
| **4. Prefer Parallel** *(Throughput fan-out)* | Frozen contracts, strictly disjoint write sets (or read-only), high per-slice compute cost (>3–5x cold-start), and a cheap objective fan-in arbiter (tests, schemas, numeric metrics). | Independent optimization tracks; sharded time-window surveys; zero-overlap isolated module development; disjoint subsystem audits. | Peer leaves without cross-`depends_on` (or isolated worktrees), bounded by provably orthogonal boundaries. |
| **5. Preserve epistemic independence** | M3 requires sealed independent judgments on one frozen premise. Peers have zero visibility into each other's reasoning, artifacts or verdicts until all have sealed their contributions. | Orthogonal blind review, first-round design proposals and independent hypotheses during a plateau. | Run concurrently or in isolated time slots. Cross-examination and aggregation begin only after sealing. |

Simultaneous execution, a typical width of `K = 2–4` and the `3–5×` ratio of task duration to startup and integration costs are scheduling defaults. Calibrate them against measured cost and quality while preserving independence.

**Topology authoring heuristic**: merge adjacent steps into one persistent leaf unless you hit an **M3 causal/privilege wall (Tier 1)**, an **epistemic isolation need (Tier 5)**, or a **high-cost provably orthogonal throughput slice (Tier 4)**. When Tier 3 is uncertain, test the simpler vs. split topology via 3-way counterfactual evaluation instead of guessing.

### 3. Guidance-First, Anti-Scar Discipline, and the Irreducible M3 Boundary

Reserve hard deterministic gates strictly for **irreducible M3 invariants**: physical/numerical truth, authorization/permissions, blind isolation, durable side-effect/resource safety, and live machine-consumed contracts. Everything else belongs in concise guidance, better factual visibility, or improved tool ergonomics.

- **Single-Owner Three-Layer Prompt Boundary**:
  - *Host runtime*: raw facts, URIs, digests, effective limits, tool specs, and deterministic M3 enforcement (no behavioral essays, per-backend choreography, or exhaustive-read nags).
  - *Workflow instructions*: topology, handoffs, and settlement semantics (no duplicated domain craft or copied wire schemas).
  - *Role Skills and on-demand reference cards*: domain craft, judgment heuristics, and symptom-indexed hardware/OS physics (no single-incident anecdotes or arbitrary byte/grep quotas).
- **Anti-scar lifecycle**: fix causal mechanisms and check relevant peers before adding rules; when a **mechanizable** failure class or concrete bug recurs twice or more, eliminate the root cause first or extend an existing deterministic test, linter, schema, diagnostic, or structural check (building a standalone tool only when existing checks cannot cover it); keep non-mechanizable design or judgment guidance advisory rather than turning it into brittle ratchets; replace living authority docs in place and physically archive superseded specs so search hits live truth only; challenge proposed restrictions as rigorously as bugs; when retiring hard static ratchets, empirically audit frontier models and reintroduce only verified regressions as **non-blocking advisory warnings**.

### 4. Zero-Sunk-Cost Tool Ergonomics and Externalized Memory

- Keep custom Ergora code strictly where it outperforms alternatives on real constraints (for example, pre-exec confinement, neutralized Git accounting, and edge-case diff hygiene); replace brittle commodity parsers and sanitizers with mature low-footprint packages.
- Surface real installed tools, profiler recipes, and filesystem storage tiers (avoiding slow network mounts for temporary test/scratch files) directly to working actors. In networked environments, permit isolated on-demand tool use without polluting project manifests or breaking offline `network: []` leaves.
- Never trust LLM compaction summaries as authoritative experiment state; retain constraints, candidate identities, measurements, and warning signatures mechanically outside the conversation. Expose multi-round archives via bounded lazy catalogs (avoiding per-file grant-count cliffs) and surface cross-project fixes via bounded, signature-matched advisory pointers rather than compulsory `0..EOF` reads.

### 5. Scientific Evaluation: Immutable Truth Plus `assumption_challenge`

Autonomous experimentation requires two seemingly opposing guarantees simultaneously:

- **Zero self-certification**: neither an executing actor nor a reviewer may fabricate measurements or silently relax acceptance rules. Promotable gains must originate from an authenticated independent measurement producer (local sandboxed verifier or host-owned remote collector feeding a pinned verifier), and unverified observations cannot advance the working incumbent.
- **First-class evaluator challenge**: statistical gates or frozen configuration assumptions can themselves be defective (for example, small-sample empirical noise thresholds causing high false-rejection rates on byte-identical runs). Separate scientific revisability from in-flight authority: allow actors or reviewers to emit an evidence-backed `assumption_challenge` referencing authenticated control receipts to hold an exact candidate ref for operator adjudication, version any approved contract revision, and regrade (or remeasure) transparently while deduplicating spam and granting zero bonus budget.

### 6. Abstracted Empirical Lessons Behind These Rules

| Abstracted failure pattern | Structural root cause | Permanent Ergora safeguard |
|---|---|---|
| High framework ceremony overhead and handless planner misestimation | Mandatory 3-leaf serial pipeline splitting observation from execution | Mode-B milestone sprints with unbroken local probing; skip serial review on unchanged-incumbent exploration |
| Valid long-running work killed over static attachment re-reads | Compulsory `0..EOF` byte-coverage gate applied blindly across rounds | Delete compulsory `0..EOF` and filename `required_read` gates; keep range auditing observational |
| Unbounded external failures burning long cluster compute | Post-hoc agent-only polling without independent fatal-error detection | Host-side fast-fail watchdog (`<=60s` abort on fatal rank errors) + pre-send operation reservation |
| Silent performance fallbacks missed across repeated runs despite sibling fixes | Strict project/commit memory filters hid cross-track remedies; warnings unindexed | Automatic warning-signature extraction + bounded advisory cross-project sibling pointers |
| Valid speedups discarded by noisy gates, or fabricated measurements accepted | Rigid unchallengeable thresholds paired with unverified measurement fallback | Delete reviewer-originated measurement authority; require independent provenance + evidence-backed `assumption_challenge` hold/regrade |
| Author prose leaking into blind reviews; multi-round archives hitting grant caps | Flat writer evidence drops exposed directly to reviewers and expanded per file | Producer-assigned 3-class provenance + 2-phase blind disclosure + single bounded lazy evidence catalog |
| Counterfactual evaluators certifying cheaper broken templates | Parsimony tie-breaking lacked an objective behavioral eligibility floor or physical repeat IDs | Require minimum target behavioral eligibility and distinct physical measurement identities before comparative selection |

## Consequences

- Future Ergora workflows, host runtime changes, and bundled templates should classify themselves explicitly under **Shared Core**, **Mode A**, or **Mode B**, applying tight isolation where independence is the product and continuous working memory where iterative discovery is the bottleneck.
- New constraints require passing the irreducible M3 test; heuristic or stylistic rules belong in concise guidance or non-blocking diagnostics rather than hard CI or runtime locks.
- Documentation, governance tests, and preset libraries stay lean by retiring obsolete mechanisms in the same change rather than accumulating historical scar layers.
