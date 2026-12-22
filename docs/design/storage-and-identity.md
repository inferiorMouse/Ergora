# 2. Storage, identity and safety

English · [简体中文](../zh-CN/design/storage-and-identity.md) · [Documentation](../README.md) · [Design overview](overview.md)

A process dies just after a scheduler accepts a costly Job. On disk the last fact may be “intended to send.” The same record could exist if the process died just before the call. **Recovery must preserve that uncertainty** until the provider or an authorized operator resolves it.

## Why one local database?

[SQLite WAL](https://sqlite.org/wal.html) lets readers inspect committed state while one writer updates the control record. [State](../../src/ergora/storage/state.py) requires WAL for writable connections, enables foreign keys and uses `synchronous=FULL`. Short transactions let a STOP request compete for the writer without waiting behind a network round trip.

Stage B retired the Temporal subsystem. Event-history replay and a worker fleet are valuable when coordination spans services. For one operator, running that infrastructure and maintaining replay-compatible workflow code added another service to recover. Local state works without a database daemon. It also gives up distributed scheduling and multi-host writers. Keep the database on storage that supports SQLite locking and shared memory.

“Single file” describes the main database. A live WAL can contain committed pages, SQLite may use a shared-memory sidecar, and large artifacts live separately. Copying the main file alone can lose evidence. Follow the [offline backup and migration procedure](../architecture/state-migrations.md).

## Which identity protects which write?

| Identity | Failure it prevents |
|---|---|
| Schema version and writer token | An already open, obsolete connection changes a surviving table. |
| Run `fencing_epoch` | A displaced coordinator commits a late result as the current owner. |
| `operation_key` and request digest | A retry turns a lost reply into another submission or substitutes a different request. |
| SHA-256 and byte length | A path still exists but its payload changed. |

With `SCHEMA_VERSION = 3`, the application identity is `ERG3`. Each of the 18 active standard tables has a trigger for each of `INSERT`, `UPDATE` and `DELETE`. The 54 writer fences check a connection-specific token (existing pre-retirement `ERG3` homes carrying the 5 retired issue/writeback tables also keep their 15 retired writer triggers enforced). Changing `user_version` alone would leave an open `ERG2` writer able to mutate rows. These compatibility checks assume the database administrator is trusted.

An `ERG2` database is refused fail-fast before acquiring locks, backing up, or mutating any bytes or WAL files. Under the initialization lock, a compatible unversioned database (`user_version = 0`, `application_id = 0`) records `data_version`, writes an integrity-checked SQLite backup when existing objects are present, rechecks data and schema after `BEGIN IMMEDIATE`, creates the 18 active tables and 54 `ERG3` writer fences, and commits both header IDs together. A failed check rolls back and retains any completed backup. [Migration tests](../../tests/test_state_migrations.py) cover fail-fast legacy refusal, initialization backup, concurrent changes, rollback and stale writers.

## Publish bytes before references

A directory of mutable JSON files makes an atomic update across records difficult. Putting every large archive into the control database would couple bulk transfer to the writer. The [blob store](../../src/ergora/storage/blobs.py) keeps payloads smaller than 65,536 bytes inline. At or above that size it publishes immutable files addressed by SHA-256 before committing the reference.

[File publication](../../src/ergora/storage/assets.py) syncs bytes and directory entries. Exclusive publication handles a concurrent winner by checking the existing bytes. Reads check regular files, reject symlink substitution along the blob path and verify length and digest. On Linux, opening components relative to pinned directories with `O_NOFOLLOW` avoids relying on an earlier path check alone. A crash can leave an unreferenced file. The ordering avoids committing a pointer to bytes still being written.

## The lost-reply case

```mermaid
sequenceDiagram
  participant H as Host
  participant D as SQLite
  participant P as Provider
  H->>D: Reserve attempt and key
  D-->>H: Commit waiting state
  H->>P: Submit with original key
  Note over H,P: Reply lost
  H->>P: Look up original key
  alt Handle found
    P-->>H: Original handle
    H->>D: Bind handle
  else No reliable answer
    H->>D: Record unresolved state
  end
```

For a new Job, the [operation journal](../../src/ergora/autopilot/state/external_ops.py) checks the active run, epoch and STOP fence. Only the caller that inserted the intent may submit, outside the transaction. Reusing the key with a different run, leaf, attempt, provider or digest fails. A matching retry reads the record. Recovery looks up the key or observes the saved handle. Inconclusive lookup leaves `unknown_resolution_required`.

This gives at-most-once submission on that host path. A crash before the send can mean **zero** submissions. End-to-end deduplication depends on provider behavior. The [interruption tests](../../tests/test_external_operations.py) exercise this distinction. Measurements have [their own recovery path](execution-and-data-plane.md).

## Time and ownership also have identities

The [native budget clock](../../src/ergora/runtime/budget_clock.py) compares UTC elapsed time with Linux `CLOCK_BOOTTIME` under the original boot ID. It uses the larger elapsed time and refuses a changed boot or clock discontinuity. Restarting cannot renew a budget.

A PID can be reused. The optional [local GPU pool](../architecture/decisions/0009-local-gpu-pool-ownership-and-subreaper-guard.md) journals exclusive leases, checks socket peers and uses a guard to track process generations and descendants. A lost reply calls for journal readback. STOP requests cleanup. The owner still needs evidence of actual release before reuse. This coordinates cooperating local clients only.
