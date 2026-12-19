# 5. Execution, isolation and verification fidelity

English · [简体中文](../zh-CN/design/execution-and-data-plane.md) · [Documentation](../README.md) · [Design overview](overview.md)

A graph can finish while a remote Job still owns hardware. A verifier can read the right candidate on a kernel that lacks a required isolation feature. To interpret “passed,” ask which component ran, what it could reach, and which failure the check could actually expose.

## A bounded graph inside a longer operation

Standalone graphs and checkpointed Autopilot share [`run_round` and `run_window`](../../src/ergora/graph/kernel.py). The kernel settles completions and reserves ready nodes within global and ancestor concurrency limits. The caller supplies the reservation, dispatch and settlement logic. The coordinator checks for intervening completions and STOP before releasing a reserved batch. Keeping these responsibilities distinct lets two callers share scheduling without giving an in-memory queue authority over durable attempts.

[`LoopNode`](../../src/ergora/graph/loop.py) wraps an acyclic body with a positive round limit. STOP takes priority. A finite metric can meet an `at_least` or `at_most` target early. A feedback edge inside the DAG would obscure when a round ends, which budget remains and which candidate produced a measurement. [Bounded rounds](../training/controllers.md)

## Match isolation to the authority granted

A declared read-only role cannot constrain arbitrary native code. The [acceptance launcher](../../src/ergora/autopilot/workspace/execution/sandbox.py) resolves a profile from the admitted command and pins, then checks the host. Probe the effective [Linux Landlock ABI](https://docs.kernel.org/userspace-api/landlock.html) because a release label can hide backports or disabled features.

| ABI | First upstream kernel | Incremental kernel capability |
|---|---|---|
| 1 | 5.13 | Filesystem access including read, write and execute |
| 2 | 5.19 | `REFER` for cross-directory linking and renaming |
| 3 | 6.2 | `TRUNCATE` mediation |
| 4 | 6.7 | TCP bind and connect restrictions |
| 5 | 6.10 | `IOCTL_DEV` for device controls |
| 6 | 6.12 | Scoping of signals and abstract Unix sockets |

These are kernel capabilities. The [runtime](../../src/ergora/runtime/landlock.py) uses filesystem masks through ABI 3 and selects TCP controls at ABI 4+. A higher observed ABI alone says nothing about use of the later rights.

- **`strict_acceptance`** requires ABI 4 or later for arbitrary candidate code. Landlock restricts TCP bind and connect alongside seccomp. An older kernel fails admission for this path.
- **`read_only_detached`** permits a pinned, isolated Python packager to inspect detached material as data. It has zero writable grants and cannot receive measurement authority. A command that needs a temporary file can fail even in check mode.
- **`pinned_offline_verifier`** is a separate, pinned read-only path for authorized verification inputs. On ABI 1–3 these two narrow profiles use `landlock_v1_seccomp`, with seccomp enforcing network restrictions. On capable hosts both retain the ABI 4 TCP tier.

The launcher binds its acknowledgment to the policy and effective controls. Recording the observed ABI, selected floor, masks and writable grants lets inspection check what was enforced at launch. Relaxing arbitrary-code isolation to make packaging work would change the safety of every candidate check. [Kernel tests](../../tests/test_landlock.py)

## Who owns a Job after dispatch?

A command Job needs the selected root request, shell permission and an explicit tool grant. [`JobRunner`](../../src/ergora/runtime/jobs/contract.py) separates submission, observation, cancellation and artifact retrieval. Lookup by key is an additional recovery capability. Local execution supervises a process tree. Kubernetes observation follows the original batch Job UID and its Pods, since a name can be reused.

On Linux a [subreaper](../../src/ergora/runtime/process/subreaper.py) can adopt orphaned descendants. Waiting for the parent alone misses grandchildren. The supervisor must stop owned processes, reap them and report cleanup. For GPU work the lease owner also needs release evidence. A cancellation request, process exit and safe reuse are three different facts.

## Who can report a measurement?

The conceptual `WAITING_EXTERNAL` state is serialized as `waiting_external` in the [operation journal](storage-and-identity.md). For a remote trial, the host reserves the operation and freezes the configuration before calling the admitted [`MeasurementProvider`](../../src/ergora/autopilot/policy/_types.py). The writer cannot choose the collector, handle or receipt.

[Measurement recovery](../../src/ergora/autopilot/state/_measurements.py) uses `lookup` with the original key after an uncertain `submit`. A missing handle leaves the send unresolved. `collect` can report pending. Terminal readback must match the original handle, key and frozen contract before the host seals verifier inputs. `cancel` must account for cleanup. A pinned local verifier instead runs as the supervised local operation. A generic Job observation cannot substitute for either path.

## The verification fidelity ladder

Choose the least expensive test that retains the failure mechanism. Higher levels answer additional questions.

| Level | Evidence | A failure it can expose |
|---|---|---|
| 0 | Unit tests, mocks and injected interruptions | A repeated request spends the same decision twice. |
| 1 | [Static DAG and write-ownership checks](../../tests/test_architecture_boundaries.py) | A new import cycle or caller bypasses a guarded mutation. |
| 2 | [Wheel built from a committed archive](../../scripts/ci/build_wheel.py), optionally rebuilt and compared by digest | Untracked inputs or nondeterministic packaging change the distribution. |
| 3 | [Installed payload checks](../../scripts/ci/run.py) and an end-to-end consumer outside the checkout with empty `PYTHONPATH` | A real provider factory depends on source-tree imports or receives configuration in the wrong shape. |
| 4 | The target kernel, hardware and distributed workload, or a frozen large change with live reviewers | A slow rank, allocator pressure or a review timeout changes the outcome. |

At level 3 the [provider loader](../../src/ergora/interfaces/terminal/measurement_provider.py) excludes the mutable workspace from the host import path and passes a supplied configuration dictionary as one positional argument. A permissive mock can miss both problems. The empty-path consumer is a separate check. The CI pytest runner supplies its own plugin path.

For a multi-node speed claim, preserve the default workload, topology, clock conditions, scoring window and quality checks. Compare paired runs including slow ranks. Measure device usage alongside allocator statistics in the same phase. Keep intrusive profiling outside timed windows. For a [large review](coordination-and-parallelism.md), preserve the packet, deadlines and independent defect judgments. Passing lower levels leaves these boundaries open. [Testing guide](../architecture/testing.md)
