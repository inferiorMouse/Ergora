# 6. Recovery and Isolation

English · [简体中文](../zh-CN/chronicles/06-recovery-and-isolation.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*Twenty-Eight Correct References and a Wrong Diagnosis — and Sandboxing on Linux 5.15*

The report said `verified_refs`. We could open every source the author cited. That made it unusually easy to find the mistake.

## The missing branch was in the installed code

On 18 December 2026, at `12e7a189`, we investigated logs from two separate 32-GPU training jobs. Across eight diagnosis and repair runs, six paused on budget. Timeouts and malformed nested JSON consumed attempts. With the same evidence and a shorter objective in Chinese, Gemini `xhigh` finally produced a report with **28/28 references resolved**. It succeeded on the revised task.

For the first job, the immediate out-of-memory diagnosis was sound. A 16 MiB allocation met 7.19 MiB free on a 139.80 GiB device. The author went further and ruled out fragmentation from a ratio of allocator counters. Those counters could tell us how many bytes were held. They couldn't tell us which blocks could satisfy the failing request.

For the second job, the report blamed extra keyword arguments for a convolution fallback. The cited caller really did forward them. But the installed wrapper filtered extra arguments and separately rejected non-unit dilation. The strongest explanation for the path we examined was **dilation 3**. A whitelist at the caller would leave that condition intact.

In a separate control, Codex `high` produced a repair for the second incident that passed independent Gemini review. It explicitly selected an equivalent convolution for the ordinary uncached dilated path. With real weights, **22/22 CPU cases** matched bitwise on outputs, input gradients and weight gradients. The broader check had **45 passes, one unchanged baseline failure and six GPU skips**. We still lacked original rank-by-rank attribution, CUDA dispatch evidence, speed measurements and 32-GPU parity for this repair. A later experiment cannot retroactively fill those gaps.

## A check that needed to write

That day we ran into another misleading label. A package synchronization command offered a check mode. On Linux 5.15, with Landlock ABI 1 and no writable grants, it failed because it needed temporary storage. The installed launcher could inspect dependency pins and compare the compiled manifest, lock and permissions under the same policy. We had put preparation and inspection on the wrong sides of the sandbox.

The change in `08d08969` moved staging to the host. A pinned `read_only_detached` packager could then inspect the frozen product as data, with no writable grants and no measurement authority. The kernel probe on that host produced `landlock_v1_seccomp`. ABI 1 supplied filesystem restrictions. The Landlock network mask was zero, and seccomp enforced the network restriction. **Strict acceptance of arbitrary code still requires ABI 4+**, with Landlock TCP controls alongside seccomp.

At `abc910b3` we completed a template audit on that host. A callback field mismatch paused the host check. We retried just that check, preserved the original author's output and reached blind approval and cold replay. Restricted profiler counters remained unverified.

## Which part is safe to repeat?

Repeating an inspection is very different from repeating a paid submission. Consider a crash after the provider starts a job but before the host saves its handle. The host has already committed the request identity and a unique `operation_key` in SQLite. We call the state `WAITING_EXTERNAL`. The record spells it `waiting_external`. Only the caller that inserted it may submit, outside the transaction.

Recovery looks up that original key. A known handle lets us observe the same job. Without authoritative resolution the operation stays unresolved for reconciliation or explicit operator action. A STOP request doesn't prove the workers have exited, either. We need evidence of release before reusing resources.

A model upgrade might cure the JSON failures. Retest that with the original long objective and measure retries separately from causal accuracy. The [sandbox](../design/execution-and-data-plane.md) still depends on probed capabilities, and the [operation journal](../design/storage-and-identity.md) can guarantee at-most-once submission through the admitted host path. Exactly-once execution end to end also depends on the provider.

[Next · 7. Dependencies and Simplicity](07-dependency-decisions.md)
