# Test source and qualify an installed wheel

English · [简体中文](../zh-CN/architecture/testing.md) · [Documentation](../README.md)

## Source governance

Run `python -m pytest tests/test_repo_governance.py tests/test_architecture_boundaries.py`. These suites check public hygiene, bilingual files and links, CLI parity, write ownership, Ruff/Pyright targets and the absence of directed package cycles. Graph and job tests exercise STOP, bounded rounds, original-ID recovery and executor cleanup. Prompt tests compare the actual shared bytes and per-attempt measurements. [Source map](module-map.md)

`tests/architecture/sloc_ratchet.json` lists only production modules above 600 lines. The count includes docstrings and excludes blank and comment-only lines. For decomposed modules, `complexity_ratchet.json` limits inherited Ruff findings by function and rule. Tighten the recorded value on improvement and remove the entry when the function meets the threshold.

## Installed-wheel qualification

From a clean committed checkout with the build requirements installed, run:

```bash
python scripts/ci/build_wheel.py --verify-reproducible --outdir dist
python scripts/ci/qualify.py run-local --wheel dist/ergora-0.2.0-py3-none-any.whl --outdir ../qualification
```

Use a fresh qualification directory and keep generated artifacts outside the tracked source. Both independent builds archive the same commit, fix the build epoch and hash seed, and compare SHA-256. The manifest records wheel entries and tool versions. The qualifier installs the supplied wheel with extras into a new environment, binds every group to the same wheel, and compares the union of Linux test node IDs to a separate full collection. Inspect the bundle, group results, platform skips and static-check logs.

## Site and platform checks

`mkdocs build --strict` builds both locales with the docs extra installed. Portability CI exercises the shared wheel on Linux and Windows. A local Linux run records only the platforms and services it actually exercised.
