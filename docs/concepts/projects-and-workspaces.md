# Projects and Workspaces

English · [简体中文](../zh-CN/concepts/projects-and-workspaces.md) · [Documentation](../README.md)

Ergora separates your business repository from control-plane state and runtime workspaces. This boundary keeps project history clean and makes recovery explicit.

## Three separate locations

A lightweight project uses the first two locations. A registered execution environment can add a third.

1. **Business Git repository**: Your code repository (such as `$WORK_DIR/demo-repo` for `demo-opt`). Ergora reads pinned commits and exports candidate branches without editing your active checkout.
2. **Control home (`ERGORA_HOME`)**: Local SQLite state, project registrations, Agent and Workflow definitions, frozen manifests, and saved `runs/` receipts.
3. **External execution state (`STATE`)** holds execution ledgers, worktrees, and process logs for the registered installation.

```mermaid
flowchart LR
  Repo["Business Git Repo (demo-opt)"] -->|"Pinned commit + read-only spec"| Control["Control Home (ERGORA_HOME)"]
  Control -->|"Explicit approval + digest"| State["External Execution State (STATE)"]
  State -->|"Candidate branch export"| Repo
  State -. "Original receipts + archives" .-> Control
```

## Lightweight vs unified registration

Ergora supports two project registration levels.

- **Lightweight project (`ergora project add`)**: Registers a project ID, repository path, and tool bindings. This level supports static compositions, single-leaf calls (`run-input`), memory, Skills, and the local console.
- **Unified registration (`ergora project register`)**: Adds normalized execution directories (`installation`, `config_directory`, `state_directory`), allowed write paths, and trusted check commands required by formal six-stage development tasks.

## Concrete `demo-opt` example

In the [Getting Started guide](../getting-started.md), one command registers `demo-opt` against a synthetic Git repository:

```bash
ergora project add demo-opt --repo "$WORK_DIR/demo-repo"
```

Read the current revision with `ergora project show demo-opt` before a revision-checked update. A static workflow preview identifies the definition and grant independently of the project. When `root/author` runs in `text-only` mode, Ergora executes inside a new empty working directory and leaves `$WORK_DIR/demo-repo` untouched.

## Candidate branches and backup boundaries

Formal development tasks export reviewable changes to a separate local branch rather than pushing or merging upstream. Control-home backups (`ergora ops state backup "$BACKUP/control" --offline`) cover only `$ERGORA_HOME`. For [full task recovery](../operations/backup-recovery.md), archive the execution configuration (`CONFIG`), state (`STATE`), installation and business Git repositories in the same offline window.

## Next reading

- [Register a project](../projects/registration.md)
- [Back up and restore the local task stack](../operations/backup-recovery.md)
- [Issue context](../projects/issues.md) · [Candidate actions](../projects/candidate-actions.md)
