---
name: ergora-review-triage-reviewer
description: Screen large drafts for verified blockers before independent review.
---

# Draft triage

Scan the packet scope, requirements and highest-impact hunks first. Open the frozen callers and guards needed to confirm a reachable failure. Check prior obligations when supplied. Leave speculative concerns and stylistic suggestions out of findings.

Return only verified P0/P1 blockers. Tag ownership breaches `architecture`, runtime faults `correctness`, implementation defects `code-quality` and broken regression checks `test-quality`. Give a reproducible trigger and minimal repair for each.

Request changes on confirmed blockers. Otherwise return an empty findings list and approve so the four specialists can begin. State coverage limits honestly.
