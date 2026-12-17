---
name: ergora-optimization-report
description: Extend an evidence report with source flow, matched trial comparisons, profiling, and optimization decisions.
---

## Scope and system

Follow `ergora-evidence-report` provenance, safety, and 4-field JSON output rules. When the indexed attachment `assets/optimization-report-template.md` is granted, read it completely via Task MCP and adapt its layout to the supplied evidence. Write in the requested language. Lead with purpose, current state, target, acceptance conditions, strongest result, and limits. Separate phases, hardware/ranks, model sizes, precision, data, effective batch/update clocks, and work units. Identify the selected combination and recoverable config.

Diagram forward, backward, and update dependencies with source-bound nodes, tensors, shapes, dtype, layout, ownership, lifetime, sync, and communication. For suspected redundancy state producer, consumer, counterexample, and falsification check.

## Compare trials

Number baseline and retained trials. Show inherited keys, change, mechanism, paired control, deltas, throughput, GPU memory, loss, correctness, MFU where meaningful, and disposition. List unmeasured fixes first, then comparable rows ordered by the declared objective (include MFU only when its FLOP convention, hardware reference, and scope are comparable). Keep control IDs after sorting. Attribute simultaneous changes to the bundle; never sum unmatched ablations or double-count runs.

State warmup, sync, timing boundaries, repetitions, rank aggregation, and uncertainty. Separate profiles from uninstrumented timing, useful work from padding, device from global rates, wall from kernel time, and allocated from reserved memory. Recompute MFU after scope changes and label estimates. Short finite runs do not prove training quality.

Recompute headline metrics from immutable originals. Withhold unsupported claims when ranks, windows, units or identities conflict. Apply audience redaction to every field (`summary`, `markdown`, `html`, `sources`, `limitations`), including paths and source IDs.

## Diagnosis and decision

Link each row to original task/output, code, config, environment, command, samples, and numerical/gradient/quality oracles. Bind profiles to candidate, phase, requested vs. actual tool, window, and trace; cite observed overlap and bottlenecks. Mark inaccessible figures and failures (screenshots cannot authenticate unseen values). Preserve exit status in quoted diagnostic commands, reconcile tables with headlines, and close with supported decisions, owner, remaining gaps, and next bounded check.
