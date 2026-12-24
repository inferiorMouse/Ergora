# Critical-Path Profiling & Roofline Attribution

*Reference clues only — treat as diagnostic hypotheses to verify against live source and on-box measurements, never as verdicts.*

## Disambiguate What Actually Limits Step Time

- **Interval unions, never summed kernel time**: Compute exposed compute, exposed communication, and host gaps via timeline interval unions on the limiting rank. Summing stream durations hides overlap and masks concurrent-stream SM/HBM contention that can make end-to-end step time *slower* even when a single kernel looks faster.
- **Coincident vs. blocking communication**: Visible collective or copy spans running alongside compute are coincident work until a dependency (wait/sync/empty compute stream) proves they block the critical path.
- **"100% busy" mirages**:
  - Long collective kernels or 100% CPU polling threads usually indicate an **upstream straggler rank** or exposed communication, not compute saturation. Align per-rank step markers to isolate the earliest lagging rank.
  - Microsecond gaps between short GPU kernels with busy CPU launch calls = **host-launch bound** (favor explicit fusion, host-overhead removal, or CUDA Graphs). Back-to-back GPU kernels with low Tensor Core utilization and high HBM bandwidth = **memory-bandwidth bound** (favor fusion or logit chunking).

## Measurement Hygiene & Anti-Distortion Traps

- **Profiled != timed**: Never quote step time or MFU from CUPTI/Kineto/tracer-enabled steps; warm up steady state before tracing and pair every diagnosis with an unprofiled A/B timing window.
- **Counter-replay artifacts**: Hardware counter profilers (`ncu`, `rocprof-compute`) often lock base clocks and flush L2 between replay passes, distorting cache-resident kernels and roofline ratios; run critical-path timeline analysis (`nsys`, Kineto/HTA, `rocprofv3`) first and disclose clock/cache settings.
- **Anti-cheat microbenchmarks**: Synchronize the full device before and after timing (never rely on bare default-stream events alone, which miss work offloaded to auxiliary streams) and verify warm-cache, real-shape, real-caller baselines.
