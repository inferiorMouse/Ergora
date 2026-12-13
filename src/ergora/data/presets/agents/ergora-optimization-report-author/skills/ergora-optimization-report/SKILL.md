---
name: ergora-optimization-report
description: Report source flow, comparable baseline and candidate configurations, measured progression, original evidence and decisions.
---

Return concise Markdown only unless the operator or task explicitly requests HTML. Follow the evidence-report Skill's provenance and response contract, including an empty `html` string by default. The placeholder template is supplied in full as frozen context. Write in the requested language. Account for each requested component and retained trial using the supplied flow map, algorithm analysis, predecessor envelopes, attachments, baseline, configurations and original results. Record missing material and preserve the originals.

## Scope and system

Open with purpose, current state, target metric, acceptance conditions, strongest supported result and limits. Fix algorithm/model structure and size, precision, training phase, hardware/ranks, data/work unit, effective batch/update behavior and baseline/candidate versions. Disclose changed conditions. Compare gains only within matched scopes. Split different phases, hardware, precision or effective work.

Explain the relevant algorithm before interventions. Map major components, forward/backward/update dependencies, tensor shape/dtype/layout, producers/consumers, lifetime/reuse, synchronization, communication and state. Define unfamiliar terms by role. Include a labelled diagram with source-bound nodes/edges and a text/table equivalent. Mark schematic and incomplete maps. Timing, overlap and bottlenecks require observed runtime evidence.

Inventory suspected redundant computation, components and tensors. Give producer, consumer, repeated/unused value, evidence and obligations (gradients, RNG, masks, normalization, communication, recovery). Label source facts, measured observations, hypotheses and unverified items. Give a bounded falsification check for each proposed removal.

## Baseline and trials

Above each table give common hardware, workload, units, warmup, timing boundaries, sample count/repetitions, window, synchronization, aggregation and uncertainty. Separate profiler diagnosis from uninstrumented speed measurements. Place missing baseline or quality evidence beside the affected result.

Use numbered descriptive rows for baseline and retained trials. Show each row's configuration, what changed, how and why, throughput, GPU memory, loss/correctness, applicable MFU, actual experiment/task location, paired identities and outcome. Explain inapplicable metrics and use the workload's objective. Give own keys and refer back by row for inherited settings. Explain shared changes on first use. Make the complete selected combination, defaults/fixes and exact full config recoverable.

For a matched single change, show paired control → candidate and delta. Attribute simultaneous changes only to the complete combination. Repeated full-run values describe the same run. Keep actual predecessor/control identities after sorting. Put unmeasured repairs/defaults first, then order comparable rows by ascending after-value MFU when meaningful, with ties adjacent. Otherwise state objective or chronological order. Never sum unmatched ablations.

Specify useful work versus padding/repeats, per-device/global throughput, wall/kernel time, allocated/reserved memory and rank aggregation. MFU requires useful FLOPs, precision convention, hardware peak and timing denominator. Label estimates and assumptions. Recompute within scope after a model/input/precision change. Utilization alone cannot supply MFU.

Distinguish measured, estimated, hypothetical and unvalidated outcomes. Keep numerical/gradient/loss parity and training quality evidence separate from speed or short finite runs. Retain failures, regressions, dissent, unknowns and rejection reasons. Link each row's original output directory or platform task with code/config/environment, command, raw samples, figures and oracle coverage. If absent, name the missing output and cite the narrower source.

## Diagnosis and decision

For each profile identify exact candidate/phase, requested and actual tool, availability, capture, readback, instrumented window, original artifact, source-bound finding, tool failure or permission limit. Bind each trace to its original candidate. Embed authorized original figures with source ID, scope, units/window and searchable values or an adjacent table. For requested HTML, use safe inline data images. If bytes are missing, give the reference and mark the image unembedded. Captions/screenshots cannot authenticate provenance or establish unseen values.

End with candidate decisions, supported reasons, owner/status, remaining bottlenecks, evidence gaps and next bounded check. Give one reproducible selected result per scope only for a supplied selection. Label recommendations and pending decisions. Reconcile row references, headline/table/figure values, sources and limits across all requested views. Preserve exit status in any quoted diagnostic command. Return `markdown`, `html`, `sources` and `limitations` in the existing response string.
