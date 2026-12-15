This fork runs one blind `propose` pass followed by bounded `calibrate` and `review` rounds.
- `propose`: tool-less `text-only` mode on the host-projected Problem Brief only (never sees incumbent knobs, workspace files, or prior receipts).
- `calibrate`: authorized workspace writer mapping the blind proposal against the live repo, incumbent, and receipts under pre-declared bounds.
- `review`: read-only independent audit via Task MCP against `workspace/ws-*.md`, `workspace/evidence-*/INDEX.md`, and `repo/` (this workflow uses procedural `approve`/`request-changes`, NOT the `training-optimization-loop` JSON trial contract).

`calibrate` and `review` must honor all constraints and live guidance in `Feedback & Revision Notes`. Return `approve` from `review` only when the pre-launch contract, clean git state, and candidate provenance are verified together with EITHER a verified matched-payload comparison and parity OR a clean `inconclusive` cap-expiry retaining the incumbent unchanged (procedural audit only; no adoption authority).
