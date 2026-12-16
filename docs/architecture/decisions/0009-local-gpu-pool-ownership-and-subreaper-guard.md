# ADR 0009: Local GPU Pool Ownership, Sentinel Fencing, and Subreaper Guard Protocol

English · [简体中文](../../zh-CN/architecture/decisions/0009-local-gpu-pool-ownership-and-subreaper-guard.md) · [Documentation](../../README.md)

- **Status**: Accepted
- **Date**: 2026-12-01

## Context

Training experiments on shared multi-GPU hosts must prevent overlapping jobs from double-booking GPUs or leaving orphaned descendant GPU processes alive after timeouts, worker crashes, or operator STOP commands. Plain file locks or PID files alone fail under PID reuse, non-main-thread grandchildren, and uncertain write crashes.

## Decision

1. **Cooperating local GPU Session daemon (`runtime/gpu/gpu_pool.py`)**:
   - One pool owner per session coordinates exclusive **GPU Leases** over a Unix domain socket with `SO_PEERCRED` peer checks, lifetime `flock`, atomic `O_EXCL`/`O_NOFOLLOW` journal & legacy sentinel files, and uncertain-write readback recovery.
   - `runtime/` stays completely decoupled from `storage/` and upper domain packages; journal persistence uses self-contained stdlib atomic primitives.
2. **Subreaper process guard (`runtime/gpu/gpu_guard.py`, `runtime/process/processes.py`)**:
   - Bounded training jobs run under a dedicated **GPU Guard** enforcing monotonic deadlines, enumerating descendants across all `/proc/{pid}/task/*/children` threads, checking PID identity before signaling, and verifying actual GPU release (NVML / process-free checks) before clearing a lease.
   - Cleanup receipts (`process-cleanup.json`) are written atomically (`mkstemp` + `0o600` `fchmod` + `fsync` + `os.link` + parent `fsync`) so crashed guardians never leave half-written cleanup proof.

## Consequences

- GPU lease accounting and teardown invariants are verifiable locally without an external cluster scheduler, at the cost of Linux-specific `/proc`, `flock`, and subreaper semantics (with explicit capability checks on non-Linux hosts).
- A lost reply or crashed owner moves leases to an explicit uncertain state requiring readback reconciliation rather than blind re-admission.
