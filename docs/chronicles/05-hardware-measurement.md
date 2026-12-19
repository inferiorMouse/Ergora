# 5. Measuring Real Hardware

English · [简体中文](../zh-CN/chronicles/05-hardware-measurement.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*The Optimizer That Became 3.5 Times Slower*

We saved 295 milliseconds per step in gradient computation. Then we looked one column to the right.

On 19 December 2026 we compared three separate 32-GPU H200 training workloads with recipes and mathematical objectives held fixed. The integration record closes at `2dd2d411`. Here is the visual encoding run, scored by model FLOPs utilization (MFU) on the slowest rank.

| Configuration | Gradient, s/step | Optimizer, s/step | Physical HBM, GiB | MFU |
|---|---:|---:|---:|---:|
| Baseline | 3.576 | 0.335 | 112.94 | 30.12% |
| Aggressive retention and prefetch | 3.281 | 1.181 | 139.80 | 27.15% |
| Reduced retention and prefetch | 3.440 | 0.3315 | 131.90 | 31.42% |

The optimizer took **3.525 times** its baseline time. We were 4.80 GiB over the 135 GiB limit. We cut selective retention from 12 layers to six and narrowed dispatch prefetch from 38 layers to the last 16. We gave back some gradient savings. The whole step finished **358 ms sooner than baseline**.

Allocator thrashing near device capacity fits the collapse and reversal. We changed two settings together and lack an independent allocator trace. We cannot assign the recovery to either knob alone.

## A peak needs a timestamp

In joint training, step-zero telemetry showed **80.78 GiB allocated and 106.28 GiB reserved** during backward. By the optimizer phase those numbers were **35.29 and 122.28 GiB**. Live tensors can disappear while the allocator holds on to blocks. Subtracting the two peaks would invent a fragmentation measurement from different moments. The device-level peak was **126.23 GiB**. The limit applied to physical usage.

A separate December 2026 observation flagged a regression with selective activation checkpointing via `TorchDispatchMode`. How could we lose both speed and memory headroom? Saving intermediate tensors can extend their lifetimes while the Python policy runs on individual operations. That can cost more time than replay would have taken. We lack paired measurements to verify the size of either regression or separate those costs. Treat this as a lead for a replay with identical retained tensors and dispatch tracing outside the timed window. The table above cannot isolate that effect.

## Were we even timing the same kernel?

Dynamic token compaction looked promising on a desktop GPU running a Triton fallback. On H200 the native grouped matrix multiplication path was available and the end-to-end result went backwards. Gather and scatter work and changing shapes are plausible costs. The production comparison changed more than the GPU architecture. We cannot transfer a desktop timing delta to the distributed run.

Even a log search gave false reassurance. A literal grep for `causal_conv1d_fn is falling back` missed the actual warning, which put backticks around the function name. The job kept running. We [tested the quoted spelling](../../tests/test_shared_cases_sibling_pointers.py) and checked fallback by rank. In joint training we saw fallbacks on 32/32 ranks in an earlier candidate and zero in the final one.

## Why we held the baseline

On the joint candidate, gradient time fell by 98 ms/step while model time rose by 131 ms/step. Rank zero reported 25.99% MFU. The slowest rank delivered **25.87% against 26.03%**. Quality passed and memory fell from 127.67 to 126.23 GiB. We kept the baseline.

Mean node SM clocks were about 1,879 MHz for the baseline and 1,860 MHz for the candidate. On the encoding run three nodes slowed down while the fourth sped up. Clock drift can hide a small kernel gain. Communication overlap and slow ranks can hide one too. We couldn't tell how much each contributed, so we did no speculative clock correction.

The vision-language-action run advanced from 9.25% to 12.05%, and encoding advanced to 31.42%. These are workload-specific decisions from one campaign. For the next kernel or hardware generation, repeat paired runs with clocks, dispatch hits, physical peaks and the last rank to finish. A better agent might spot the warning earlier. It still needs [measurements at the point of failure](../design/execution-and-data-plane.md).

[Next · 6. Recovery and Isolation](06-recovery-and-isolation.md)
