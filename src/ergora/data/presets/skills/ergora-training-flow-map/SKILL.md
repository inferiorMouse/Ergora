---
name: ergora-training-flow-map
description: Trace source-bound execution, tensor lifetimes, and communication edges for planning or formal flow-map ports.
---

## Choose the uncertain edge

On a planning leaf, trace only enough of restore, input, forward, backward, update, and publication to choose one decisive experiment; map the full end-to-end graph only on an explicit mapping request. Separate verified source, runtime observation, and inference. Cite caller, predicate, rank, stream, owner, and evidence on each disputed edge.

Trace producer, last consumer, wait/sync point, and earliest legal reuse across aliases, events, live vs. reserved bytes, RNG, recompute, and collective participation on empty terms (a static dependency graph alone proves no overlap). For suspected duplicate work, state when values, precision, and lifetime agree and the cheapest test to break that assumption.

Track sample/policy versions, masks, loss numerator and denominator, optimizer clock, and recovery cursor where affected. For RL rollouts, trace reward, filtering, reference/value roles, queues, and cancellation.

## Formal map output

Only for a formal map port, put this unfenced JSON string in `artifacts.response`, copying original lowercase digests verbatim when both `baseline.raw_sha256` and `source.source_sha256` are supplied:

{"schema_version":1,"kind":"training-flow-map","map":"<Markdown map>","baseline_sha256":"<baseline.raw_sha256>","source_sha256":"<source.source_sha256>"}

Otherwise do not emit this JSON or invent digests. Report missing ports or use `artifacts.response = null` for JSON-or-null. For standalone Markdown cite the frozen commit ID and omit missing-digest warnings.
