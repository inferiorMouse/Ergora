Closed-loop troubleshooting workflow: `diagnose` runs one read-only upfront root-cause analysis over baseline `repo/` and attached evidence (only `root/diagnose` attaches `ergora-root-cause-diagnosis`); `develop` executes discriminating probes and deterministic RED->GREEN repro/fixes in the granted workspace (or diagnosis-only / environment-blocked proof), strips temporary `[DEBUG-...]` instrumentation from changed files, leaves a clean git tree, and drops HEAD-stamped receipts; `review` independently audits `workspace/ws-*.md`, `workspace/evidence-*/INDEX.md`, and `repo/` at `round_end_head` in read-only mode via Task MCP.

A diagnosis-only request or verified infrastructure block stops the workflow after diagnosis without approval. Otherwise continue to develop.

All leaves must honor requirements, constraints, and live guidance in `Feedback & Revision Notes`. On revision rounds (`revise_from: root/develop`), `develop` incorporates `review`'s findings without re-running `diagnose`.

Return `approve` from `review` only when pre-fix RED or environment-block proof, upstream root-cause verification (no downstream symptom patch), real-caller GREEN + un-minimized repro (when fixing), zero `[DEBUG-` markers left in changed files, clean git status, and HEAD-matched verification receipts are independently verified; otherwise return `request-changes` with exact blockers for `develop`.
