# Goal Mode and Recovery

English · [简体中文](../zh-CN/concepts/goal-mode-and-recovery.md) · [Documentation](../README.md)

Long-running multi-agent tasks need two safeguards: explicit confirmation before locking a goal, and deterministic recovery when a process or network link fails.

## Two-step lock contracts

Across Ergora, state-changing actions follow one pattern: **preview first, confirm by exact digest second**.

- Static manifests lock on `--preview-sha256`.
- Leaf admission and runs lock on `--input-digest`.
- Formal development plans lock on exact plan SHA before implementation starts.
- Candidate checks bind the registered verification settings and exact export before launch.

```mermaid
flowchart LR
  Preview["1. Preview (compute exact SHA-256)"] --> Confirm["2. Explicit Confirm (pass exact digest)"]
  Confirm --> Run["3. Execute under Original ID + Budget"]
  Run -->|"Success"| Inspect["Read Original Receipt (workflow plumbing graph leaf / archive)"]
  Run -->|"Timeout / Interrupt / Failure"| Recover["Reconcile by Original ID or intent_sha256"]
```

## Honest scope of Goal Mode

In the terminal, `/goal <objective>` drafts a session goal and `/goal confirm` locks it. The session enforces the exit guard while locked. In Autopilot, the frozen run configuration sets the goal, budget and checkpoints. Inspect the original run before deciding a pending checkpoint. [Autopilot](../operations/autopilot.md)

## Original-identity recovery

When a run times out, crashes, or returns an uncertain external status, Ergora preserves the original task ID, run ID, `intent_sha256`, and saved `runs/` files in `$ERGORA_HOME`.

- **Leaf runs**: Run `ergora workflow plumbing graph leaf PROJECT RUN_ID` offline. Even when `run.status` is `failed`, `workflow plumbing graph leaf` returns exit `0` so you can read `input.available`, `prompt.available`, and `result.available`.
- **Job and fixed-check recovery** uses the recorded operation ID, provider handle, deadline and cleanup state. Reconcile an unknown submission before sending another request.

## Offline stack backups

Stop all writers first. Back up `$ERGORA_HOME` with `ergora ops state backup "$BACKUP/control" --offline` and inspect the backup with `ergora ops state verify-backup "$BACKUP/control"`. For [full task recovery](../operations/backup-recovery.md), archive the execution configuration (`CONFIG`), state (`STATE`), installation and business Git repositories in the same offline window.

## Next reading

- [Submit and observe the original run](../development/run-and-recover.md)
- [Supervise bounded rounds](../training/controllers.md)
- [Back up and restore the local task stack](../operations/backup-recovery.md)
