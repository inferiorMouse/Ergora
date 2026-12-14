# Foundations: storage, identity, and safety primitives

English · [简体中文](../zh-CN/design/storage-and-identity.md) · [Documentation](../README.md) · [Design philosophy](overview.md)

Every high-level guarantee in Ergora—reproducible runs, tamper-evident handoffs, crash-safe stops, and cross-platform consistency—stands on Layer 0: `storage/` and `runtime/`. If the foundation leaks file descriptors, trusts wall clocks, follows symlinks, or imports upper-layer business logic, no amount of prompt engineering above it can make the system reliable.

This chapter explains why Layer 0 is built the way it is, why its interfaces are intentionally narrow, and which subtle OS failure modes shaped them.

## Why `storage/` and `runtime/` have zero outgoing edges

In `tests/test_repo_governance.py`, Ergora enforces a strict static rule: **neither `storage/` nor `runtime/` may import any other Ergora package**, and `runtime/` does not even import `storage/`.

```mermaid
flowchart BT
  Stdlib["Python standard library & OS primitives\n(os, sqlite3, hashlib, fcntl, subprocess, pathlib)"]
  Storage["storage/\nAtomic files · Content hashing · Pinned directory traversal\nStrict URL checks · Safe Git · SQLite control state"]
  Runtime["runtime/\nMonotonic & boot-ID clocks · Process reaper\nLocal GPU pool & subreaper guard · Landlock sandbox"]
  Upper["All upper packages\nconfiguration/ · definitions/ · agents/ · autopilot/ · domains · interfaces/"]

  Stdlib --> Storage
  Stdlib --> Runtime
  Storage --> Upper
  Runtime --> Upper
```

Why draw such an unforgiving line?

- **Zero circularity at the base**: Upper layers can compose freely on top of atomic writes, safe URL validation, and process supervision without ever creating import cycles.
- **Isolated native execution (`python -P -S`)**: Several security-critical entrypoints (including native worker gates and sealed `GATE_SOURCES` modules) must remain importable with zero third-party packages installed. Keeping `storage/assets.py`, `storage/urls.py`, and `runtime/*` pure standard-library modules means core safety primitives never break because a web framework or schema library is absent.
- **Independent testability**: Storage durability, symlink rejection, clock monotonicity, and GPU process cleanup can be stress-tested directly without booting FastAPI, Temporal, or an LLM backend.

## Content identity and atomic durability

Ergora splits persistent state into two storage shapes with distinct responsibilities:

- **SQLite control-plane state (`storage/state.py`)**: Stores indexed metadata—registered projects, run records, lease tables, and pointers—under a single clean `schema_version: 1` baseline. Queries are fast and transactional.
- **Immutable content-addressed files (`storage/assets.py`)**: Stores Skill trees, Agent/Workflow definitions, frozen manifests, leaf inputs, and receipts as canonical files indexed by SHA-256.

Why not put everything into SQLite, or everything into plain JSON files? Putting large multi-file Skill trees and evidence snapshots into SQLite bloats the control database and makes offline inspection opaque. Conversely, relying only on flat directories makes concurrent listing and state queries slow and race-prone. Splitting **mutable index (SQLite)** from **immutable payload (SHA-256 files)** gives both fast indexing and verifiable offline artifacts.

### Atomic writes, binary reads, and symlink elimination

Naively calling `Path.write_text()` or `Path.read_bytes()` fails under three real-world hazards that Ergora explicitly guards against:

1. **Torn writes on crash**: All authoritative files use `write_atomic_bytes(..., mode=0o600)`—write to a sibling temporary file in the target directory, `fsync` the file descriptor, atomically `os.replace`, and `fsync_directory` so power loss or process kills never leave half-written JSON.
2. **Windows text-mode corruption**: Low-level `os.open` calls include `getattr(os, "O_BINARY", 0)` so Windows never translates CRLF or truncates binary hashes at `0x1A`.
3. **TOCTOU symlink traversal**: Checking `path.is_symlink()` and then opening `path` leaves a race window where an ancestor directory can be swapped. On Linux/WSL2, `storage/assets.py` walks directories using pinned `O_PATH | O_DIRECTORY | O_NOFOLLOW` descriptors (working even across search-only `0o111` ancestor directories without leaking file descriptors) and opens leaves via `dir_fd` with `O_NOFOLLOW | O_NONBLOCK`. On Windows, it adds reparse-point checks and pre/post `(st_dev, st_ino)` identity verification.

## Pure leaf validators: strict boundaries at the edge

Input validation fails most often when five modules each write their own ad-hoc parser. Ergora consolidates high-risk edge parsing into small, reusable pure leaf modules:

- **Strict URL grammar (`storage/urls.py`)**: A pure stdlib leaf validator shared across service bindings, A2A clients, backend adapters, and remote issue trackers. Before calling `urlsplit`, it rejects whitespace, C0/DEL/C1 control characters (`\x00-\x1f`, `\x7f-\x9f`), raw `?` or `#` delimiters, empty or zero ports (`:`, `:0`), empty userinfo (`https://@host`), and malformed hostnames (`|`). Callers layer their own transport policy (HTTPS-only, loopback HTTP, SSRF IP pinning with `ProxyHandler({})`) on top of one identical syntax parser.
- **Safe YAML loading (`configuration/document_yaml.py`)**: Replaces bare `yaml.safe_load` across Skill frontmatter, bundle manifests, and Autopilot profiles. It lazily imports PyYAML, forbids YAML anchors and aliases (eliminating billion-laughs bombs), rejects duplicate keys, rejects post-decode NUL bytes, and caps nesting depth and node counts.
- **ECMA-262 strict JSON Schema (`configuration/validation.py`)**: Python's `re` engine allows `$` to match before a trailing newline (`"run-1\n"`), which silently passes standard `jsonschema` `^...$` patterns. `StrictValidator` rewrites unescaped end-of-string `$` outside character classes to `\Z` using a single-pass $O(N)$ linear scanner (preventing quadratic backtracking on pathological inputs like `4,096 * "["`) and preserves strictness across explicit Draft 2020-12 `$schema` sub-validators.
- **Hardened Git execution (`storage/git.py`)**: Every Git subprocess strips ambient `GIT_*` environment variables, sets `GIT_NO_LAZY_FETCH=1`, and passes `-c core.fsmonitor=false -c core.hooksPath=<devnull> -c protocol.allow=never` with explicit timeouts—preventing untrusted repositories from executing arbitrary commands through `.git/config` or silently hitting the network during offline verification.

## Clocks, processes, GPUs, and the two kinds of locks

Real hardware breaks assumptions that look harmless in unit tests: NTP jumps wall clocks backward, Linux reuses PIDs, grandchild GPU workers outlive their parent process, and slow network RPCs starve operator `STOP` commands.

### Monotonic + boot-ID clocks (`runtime/budget_clock.py`)

Wall-clock timestamps (`time.time()`) can jump forward or backward when NTP adjusts or containers migrate. Ergora binds budgets and owner-receipt chains to **monotonic clock domains paired with the OS boot ID and time namespace**. Budgets are non-renewable at birth: restarting a worker or rolling over a campaign can never reset an expired wall-time or attempt limit.

### Cooperating GPU pool and subreaper guards (`runtime/gpu_pool.py`, `runtime/gpu_guard.py`)

On shared multi-GPU hosts, plain lockfiles cannot guarantee that a killed training job actually released GPU memory before the next job starts. Ergora solves this in two cooperating layers (see [ADR 0009](../architecture/decisions/0009-local-gpu-pool-ownership-and-subreaper-guard.md)):

- **Local GPU Session daemon (`gpu_pool.py`)**: Grants exclusive GPU leases over a Unix domain socket verified via `SO_PEERCRED`, backed by atomic `O_EXCL`/`O_NOFOLLOW` journals and uncertain-write readback recovery.
- **Subreaper process guard (`gpu_guard.py`, `processes.py`)**: Tracks descendants across all `/proc/{pid}/task/*/children` threads, verifies PID identity before signaling, and confirms actual GPU release before clearing a lease—preventing orphaned zombie compute processes from silently consuming HBM.

### Short metadata locks versus OS capability-fence locks

One of the most important concurrency lessons in Ergora is that **not all file locks serve the same purpose**:

| Lock class | Example | Correct lifetime | Why |
|---|---|---|---|
| **Short metadata lock** | SQLite run transactions and local intent or receipt locks around Temporal or HTTP calls | Acquire -> read/write local intent -> **release lock before any `await` or network RPC** -> re-acquire briefly to CAS-commit receipt | Holding a blocking lock across a 15-second HTTP or Temporal RPC starves concurrent `status` reads and blocks urgent operator `STOP` commands (`BlockingIOError`). |
| **Process guard lock** | Inherited process-guard file descriptors in `improvement/kernel.py` | Held through native process ownership and cleanup |

Distinguishing these two lock classes explicitly prevents both deadlocks from over-broad locking and race conditions from over-eager lock shrinking.
