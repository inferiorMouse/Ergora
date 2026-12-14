---
name: ergora-optimization-report
description: Extend an evidence report with source flow, matched trial comparisons, profiling and optimization decisions.
---

## Scope and system

Use the evidence-report provenance, safety and output rules. Consult the [layout](assets/optimization-report-template.md) when available. Write in the requested language. Start with purpose, current state, target, acceptance conditions, strongest result and limits. Separate phases, hardware/ranks, model sizes, precision, data, effective batch/update clocks and work units. Identify the selected combination and recoverable full config, including defaults and repairs.

Diagram forward, backward and update dependencies with source-bound nodes, tensors, shapes, dtype, layout, ownership, lifetime, reuse, synchronization and communication. Explain terms. For suspected redundancy give producer, consumer, repeated value, counterexample and falsification test. Preserve gradient, RNG, mask, normalization, communication and recovery obligations.

## Compare trials

Number baseline and retained trials. Show inherited keys, change, mechanism, paired control, deltas, throughput, GPU memory, loss, correctness, MFU where meaningful and disposition. List unmeasured fixes first, then comparable rows by ascending resulting MFU or declared objective/time order. Keep control IDs after sorting. Attribute simultaneous changes to the bundle. Never sum unmatched ablations or double-count runs.

State warmup, synchronization, timing boundaries, repetitions, rank aggregation and uncertainty. Separate profiles from uninstrumented timing, useful work from padding/repeats, device from global rates, wall from kernel time and allocated from reserved memory. Compute MFU from useful FLOPs, precision convention, hardware peak and elapsed time. Recompute after scope changes. Label estimates. Short finite runs cannot establish training quality.

## Diagnosis and decision

Link each row to original task/output, code, config, environment, command, samples and numerical, gradient or quality oracle. Bind profiles to candidate, phase, requested and actual tool, capture/readback, window and trace. Cite observed overlap and bottlenecks. Mark inaccessible figures and failures. Screenshots cannot authenticate unseen values.

Preserve exit status in any quoted diagnostic command. Reconcile tables, figures and headline. End with supported decisions, owner, remaining gaps and next bounded check. Return `markdown`, `html`, `sources` and `limitations` in the existing response string.
