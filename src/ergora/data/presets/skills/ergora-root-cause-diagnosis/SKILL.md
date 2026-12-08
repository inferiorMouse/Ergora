---
name: ergora-root-cause-diagnosis
description: Diagnose a reproducible failure or conflicting run evidence by eliminating causal hypotheses.
---

Record the failing caller, candidate, input and first observable divergence. Before modifying production code, inspect the repository read-only, query the original trace or receipt, and run authorized exploratory probes.
Keep observations separate from explanations. If forced `text-only` access hides the decisive evidence, name the gap and keep the cause provisional.

Formulate 3-5 competing plausible causes when ambiguity exists; for each, predict an observation that would rule it out. Choose the cheapest authorized probe on which the leading explanations disagree. Hold other inputs fixed, run a matched control, cite the raw result and discard contradicted causes. Repeat until the surviving cause predicts both the failure and the control.

Start with one investigator. Request an independent challenger only when a discriminating probe has been tried, two live explanations would lead to different fixes, and the challenger can test a distinct prediction within the remaining budget. Missing access calls for the missing artifact.

Confirming a cause earns no credit for an untested remedy: for every proposed fix, name the concrete probe and observable outcome that would refute it, and mark the remedy unverified until executed. Return the cause, trigger, refuted alternative, evidence reference and smallest verification of the fix. If the evidence cannot separate the survivors, report unresolved and name the next decisive observation. Preserve the original failed attempt.
