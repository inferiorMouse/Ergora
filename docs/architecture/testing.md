# Test source and qualify an installed wheel

English · [简体中文](../zh-CN/architecture/testing.md) · [Documentation](../README.md)

## Source governance

Run `python -m pytest tests/test_repo_governance.py tests/test_architecture_boundaries.py`. These suites check public hygiene, bilingual files and links, CLI parity, write ownership, Ruff/Pyright targets and acyclic imports across modules, directories and top-level packages. Graph and job tests exercise STOP, bounded rounds, original-ID recovery and executor cleanup. Prompt tests compare the actual shared bytes and per-attempt measurements. [Source map](module-map.md)

`tests/architecture/sloc_ratchet.json` lists only production modules above 600 lines. The count includes docstrings and excludes blank and comment-only lines. For decomposed modules, `complexity_ratchet.json` limits inherited Ruff findings by function and rule. Tighten the recorded value on improvement and remove the entry when the function meets the threshold.

## Extend one failure to related cases

Pin the original incident inputs as a named case at the cheapest real caller that exposes the fault. Use descriptive DAMP builders to hide routine setup and keep decisive inputs visible. For example, turn one rollback replay into a named parametrized matrix covering a duplicate request, a conflicting round and an invalid round. Retain real CLI parsing and process cleanup tests.

As implementations grow from `1 -> 2 -> N`, run one shared contract suite across peers. Check fakes against the same contract as the real interface. Use an independent reference model or hand-computed results for differential tests. Choose Hypothesis for complex input spaces with a clear invariant. Bound example counts and input sizes, control clocks and seeds, and keep exact failing examples.

## Protect six risks before deleting tests

For each applicable risk, name a surviving test and independent oracle. Show that the original failure still breaks the test. Keep the case when equivalent coverage is missing.

1. Recovery after a crash, OOM, rollback or partial write.
2. Concurrency and STOP races.
3. Rejection of untrusted or malformed boundary inputs.
4. Active persisted and wire formats.
5. Numerical and distributed invariants.
6. Pinned incident reproductions.

## Isolate mutable fixtures

Each worker may stage immutable inputs once for read-only reuse. Create writable state in a fresh temporary directory per case. Never clone mutable SQLite databases, WAL files, locks or grants. Recreate them through normal initialization and reap owned processes at teardown.

## Mechanical source checks

`test_suite_hygiene` compares source against the temporary `tests/architecture/test_hygiene_baseline.json` exactly. New entries, increases and stale allowances fail. Lower counts or remove entries alongside cleanup. Never add or raise them.

- New synchronous and asynchronous `test_*` functions have a 150-line cap. Existing 151–250 line cases are listed by file and symbol. The absolute ceiling is 250 lines.
- Count literal production `_private` patches by file and target for `patch`, `patch.object`, `monkeypatch.setattr` and its context aliases. Exclude same-file helpers and dunder methods. Reviewed syscall and concurrency injections still count.
- For `ValueError`, `TypeError`, `RuntimeError`, `OSError`, `Exception` or `BaseException`, including tuples containing any of them, use a precise `pytest.raises` match or capture and inspect the exception to verify the rejection. For every exception, `match=` forbids `""`, `".*"`, `".+"`, `"^.*$"` and `"^.+$"`. Ruff `PT011` requires a match only for the last two classes.
- `xfail_strict` fails unexpected passes. Isolate optional dependency skips in separate integration tests so core checks always run.

## Installed-wheel qualification

From a clean committed checkout with the build requirements installed, run:

```bash
python scripts/ci/build_wheel.py --verify-reproducible --outdir dist
python scripts/ci/qualify.py run-local --wheel dist/ergora-0.2.0-py3-none-any.whl --outdir ../qualification
```

Use a fresh qualification directory and keep generated artifacts outside the tracked source. Both independent builds archive the same commit, fix the build epoch and hash seed, and compare SHA-256. The manifest records wheel entries and tool versions. The qualifier installs the supplied wheel with extras into a new environment, binds every group to the same wheel, and compares the union of Linux test node IDs to a separate full collection. Inspect the bundle, group results, platform skips and static-check logs.

## Site and platform checks

`mkdocs build --strict` builds both locales with the docs extra installed. Portability CI exercises the shared wheel on Linux and Windows. A local Linux run records only the platforms and services it actually exercised.
