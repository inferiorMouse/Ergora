# ADR 0007: Agent Harness Gates and Two-Tier Documentation Standard

English · [简体中文](../../zh-CN/architecture/decisions/0007-agent-harness-and-two-tier-documentation.md) · [Documentation](../../README.md)

- **Status**: Accepted (updated `2026-12-01`)
- **Date**: 2026-11-30

The [current testing policy](../testing.md) supersedes the historical size and complexity limits below. Concise status updates remain useful. The author chooses their length and format.

## Context

Multi-agent development on Ergora surfaced four recurring failure modes:
1. Startup context poisoning: `docs/PLAN.md` grew to `567 KB`, causing fresh agent sessions to spend minutes ingesting history before acting.
2. Human-unreadable handoffs: `docs/HANDOFF.md` (`95 KB`) mixed high-level decisions with raw SHA prefixes, byte counts, millisecond timings, and repetitive disclaimers.
3. Missing deterministic lint, type, and complexity gates: `pyproject.toml` had no Ruff or Pyright configuration, allowing lint warnings and monolithic functions to accumulate unnoticed.
4. Monolithic CLI dispatch and vocabulary drift: `interfaces/cli.py` grew two ~1,000-line functions (`parser()` and `main()`), while glossary definitions drifted away from operational terms.

## Decision

1. **Two-Tier Information Architecture**:
   - **Human 30s Decision Layer**: Active status/handoff documents lead with concise conclusions, structured tables, and diagrams; active `AGENTS.md` (`<=150` lines), `PLAN.md` (`<=16 KB`), and `HANDOFF*.md` (`<=6 KB`) stay compact.
   - **Machine Audit Layer**: Raw SHAs, byte sizes, timings, and full verification logs live in evidence directories (`.ergora/` or delivery records) and are referenced by link only.
2. **Declarative Agent Tooling & Ubiquitous Language**:
   - Maintain `.agents/manifest.json`, `.mcp.json.example`, `.contextive/definitions.glossary.yml` + [domain glossary](../../GLOSSARY.md) (pure implementation-free domain definitions), and `.vale.ini`.
3. **Deterministic Zero-Regression Gates**:
   - Configure `[tool.ruff]` (deeper `E/F/B/I/UP/SIM/RUF/S*/PLR*` rules, `max-statements = 100`), `[tool.pyright]` (`basic` default + dual-env `PYRIGHT_STANDARD_TARGETS` under `standard` mode), and strict `[tool.pytest.ini_options]` in `pyproject.toml`, keeping tool version pins synchronized with `.github/workflows/quality-gates.yml`.
   - Enforce whole-repo zero Ruff violations (`ruff check src/ergora tests == []`), zero cross-test `from test_* import` edges, monotonic `CLEAN_COMPLEXITY_TARGETS` (`C901`, `PLR0911–0915`), monotonic `PYRIGHT_STANDARD_TARGETS`, and CI shard registration parity in `tests/test_repo_governance.py`.

## Consequences

- Whole-repo Ruff lint and cross-test import debt sit at `0`, eliminating manual clean-file lists for Ruff.
- Complexity (`CLEAN_COMPLEXITY_TARGETS`) and strict typing (`PYRIGHT_STANDARD_TARGETS`) expand monotonically as modules are cleaned.
- Clean public checkouts without local coordination records pass all governance checks.
