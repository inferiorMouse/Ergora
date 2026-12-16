"""Repository-level governance, glossary, package-cycle, Ruff ratchet, Pyright, and CLI parity checks."""

from __future__ import annotations

import argparse
import ast
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src" / "ergora"
TESTS_DIR = ROOT / "tests"

# Monotonic debt ratchets — lower these numbers as cleanup lands; never raise them.
CROSS_TEST_IMPORT_RATCHET = 0
LEGACY_COMPLEXITY_EXEMPTION_MAX = 61

# Top-level packages must form a directed acyclic graph.
ALLOWED_LEGACY_PACKAGE_CYCLE_EDGES = frozenset()
ALLOWED_LEGACY_SCC_PACKAGES = frozenset()

LEGACY_COMPLEXITY_EXEMPTIONS: frozenset[str] = frozenset({
    "src/ergora/agents/active_fixed_check.py",
    "src/ergora/agents/backend_adapters/codex.py",
    "src/ergora/agents/backend_adapters/deepseek.py",
    "src/ergora/agents/check_operations.py",
    "src/ergora/agents/invocation.py",
    "src/ergora/agents/job_readback.py",
    "src/ergora/agents/job_tool.py",
    "src/ergora/agents/packaging_consultation.py",
    "src/ergora/agents/recipient.py",
    "src/ergora/agents/recipient_gate.py",
    "src/ergora/agents/replay.py",
    "src/ergora/agents/review_requests.py",
    "src/ergora/autopilot/_agent_receipts.py",
    "src/ergora/autopilot/benchmark.py",
    "src/ergora/autopilot/observer_input.py",
    "src/ergora/autopilot/tool_nodes.py",
    "src/ergora/configuration/registration_files.py",
    "src/ergora/configuration/registrations.py",
    "src/ergora/configuration/verification.py",
    "src/ergora/definitions/agents.py",
    "src/ergora/definitions/bundles.py",
    "src/ergora/definitions/skills.py",
    "src/ergora/definitions/workflows.py",
    "src/ergora/development/dags.py",
    "src/ergora/development/review/packets.py",
    "src/ergora/development/review/sources.py",
    "src/ergora/evidence/handoff.py",
    "src/ergora/evidence/original_jobs.py",
    "src/ergora/execution/sandbox.py",
    "src/ergora/execution/verification.py",
    "src/ergora/graph/acceptance_projection.py",
    "src/ergora/graph/decision_receipts.py",
    "src/ergora/graph/frozen_plan.py",
    "src/ergora/graph/receipts.py",
    "src/ergora/graph/wake_evidence.py",
    "src/ergora/improvement/document_corrections.py",
    "src/ergora/improvement/kernel.py",
    "src/ergora/improvement/research.py",
    "src/ergora/improvement/skill_adoption.py",
    "src/ergora/interfaces/composition_preview.py",
    "src/ergora/interfaces/definitions_http.py",
    "src/ergora/interfaces/improvement_http.py",
    "src/ergora/interfaces/sessions_http.py",
    "src/ergora/interfaces/tui.py",
    "src/ergora/interfaces/web.py",
    "src/ergora/issues/application.py",
    "src/ergora/issues/candidates.py",
    "src/ergora/issues/writebacks.py",
    "src/ergora/operations/backups.py",
    "src/ergora/operations/services.py",
    "src/ergora/operations/tools.py",
    "src/ergora/runtime/action_observations.py",
    "src/ergora/runtime/cluster_allocators.py",
    "src/ergora/runtime/gpu_guard.py",
    "src/ergora/runtime/gpu_pool.py",
    "src/ergora/runtime/jobs/contract.py",
    "src/ergora/runtime/jobs/k8s.py",
    "src/ergora/runtime/jobs/local.py",
    "src/ergora/runtime/jobs/local_worker.py",
    "src/ergora/storage/candidate_exports.py",
    "src/ergora/storage/git.py",
})

# Modules importing optional extras (mcp/anyio, temporalio, fastapi/pydantic) that are not
# installed in lightweight core CI; every other first-party module under src/ergora/ is
# governed by Pyright `standard` mode by default (zero legacy type-error exemptions).
PYRIGHT_OPTIONAL_EXTRA_EXEMPTIONS: frozenset[str] = frozenset({
    "src/ergora/agents/job_readback.py",
    "src/ergora/agents/mcp.py",
    "src/ergora/agents/recipient.py",
    "src/ergora/evidence/original_jobs.py",
    "src/ergora/graph/history.py",
    "src/ergora/graph/temporal_activities.py",
    "src/ergora/graph/temporal_runs.py",
    "src/ergora/graph/temporal_tasks.py",
    "src/ergora/interfaces/autopilot_http.py",
    "src/ergora/interfaces/definitions_http.py",
    "src/ergora/interfaces/http_models.py",
    "src/ergora/interfaces/improvement_http.py",
    "src/ergora/interfaces/routing_http.py",
    "src/ergora/interfaces/sessions_http.py",
    "src/ergora/interfaces/ui_http.py",
    "src/ergora/interfaces/web.py",
})

PYRIGHT_CLEAN_TEST_TARGETS = (
    "tests/conftest.py",
    "tests/fixtures/agents_support.py",
    "tests/fixtures/document_corrections_support.py",
    "tests/fixtures/gpu_support.py",
    "tests/fixtures/issues_support.py",
    "tests/fixtures/presets_support.py",
    "tests/fixtures/registrations_support.py",
    "tests/fixtures/review_support.py",
    "tests/fixtures/workflow_support.py",
    "tests/test_repo_governance.py",
)


def _discover_src_modules(
    *,
    src_dir: Path = SRC_DIR,
    root: Path = ROOT,
    exemptions: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    modules: list[str] = []
    for path in sorted(src_dir.rglob("*.py")):
        rel_src = path.relative_to(src_dir)
        if rel_src.parts and rel_src.parts[0] == "data":
            continue
        rel = path.relative_to(root).as_posix()
        if rel not in exemptions:
            modules.append(rel)
    return tuple(modules)


CLEAN_COMPLEXITY_TARGETS = _discover_src_modules(exemptions=LEGACY_COMPLEXITY_EXEMPTIONS)
PYRIGHT_STANDARD_TARGETS = _discover_src_modules(exemptions=PYRIGHT_OPTIONAL_EXTRA_EXEMPTIONS)
PYRIGHT_CLEAN_TARGETS = (*PYRIGHT_STANDARD_TARGETS, *PYRIGHT_CLEAN_TEST_TARGETS)


def _find_tool(name: str) -> str | None:
    search_dirs = [
        sysconfig.get_path("scripts"),
        str(Path(sys.executable).parent),
        str(Path(sys.executable).resolve().parent),
    ]
    extra_path = os.pathsep.join(d for d in dict.fromkeys(search_dirs) if d)
    return shutil.which(name) or shutil.which(name, path=extra_path)


def _require_tool(name: str, purpose: str) -> str:
    tool = _find_tool(name)
    if tool is None:
        raise AssertionError(f"{name} binary must be installed to enforce {purpose}")
    return tool


# Known optional-extra top-level import names (matching optional-dependencies / durable extras).
_DECLARED_OPTIONAL_EXTRA_IMPORTS = frozenset({
    "PIL", "anyio", "fastapi", "httpx", "mcp", "prompt_toolkit",
    "pydantic", "pynvml", "rich", "starlette", "supervisor", "temporalio", "uvicorn",
})


def _imports_optional_extra(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _DECLARED_OPTIONAL_EXTRA_IMPORTS:
                    return True
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and node.module.split(".")[0] in _DECLARED_OPTIONAL_EXTRA_IMPORTS
        ):
            return True
    return False


def _pytest_import_roots(tests_dir: Path, source_path: Path | None) -> tuple[Path, ...]:
    """Return candidate pytest import roots ordered highest-priority first (source ancestors, tests_dir, other roots)."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def _add(root: Path) -> None:
        resolved = root.resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(root)

    if source_path is not None:
        cur = source_path.parent
        while (cur / "__init__.py").is_file() and cur != cur.parent:
            cur = cur.parent
        try:
            cur.resolve().relative_to(tests_dir.resolve())
        except ValueError:
            pass
        else:
            anc = cur
            while anc not in (tests_dir, anc.parent):
                if not (anc / "__init__.py").is_file():
                    _add(anc)
                anc = anc.parent
    _add(tests_dir)
    for extra in _non_package_dirs_under(tests_dir):
        _add(extra)
    return tuple(roots)


def _resolve_pep420_module(rel_parts: list[str], roots: tuple[Path, ...]) -> tuple[str, tuple[Path, ...]]:
    """Resolve ``rel_parts`` across ``roots`` using Python PEP 420 package/module/namespace precedence."""
    if not rel_parts:
        if len(roots) == 1 and (roots[0] / "__init__.py").is_file():
            return "pkg", roots
        return "ns", roots
    cur_dirs = list(roots)
    for idx, part in enumerate(rel_parts):
        is_last = idx == len(rel_parts) - 1
        found_pkg: Path | None = None
        found_mod: Path | None = None
        for base in cur_dirs:
            pkg_dir = base / part
            if (pkg_dir / "__init__.py").is_file():
                found_pkg = pkg_dir
                break
            mod_file = base / f"{part}.py"
            if mod_file.is_file():
                found_mod = mod_file
                break
        if found_pkg is not None:
            if is_last:
                return "pkg", (found_pkg,)
            cur_dirs = [found_pkg]
            continue
        if found_mod is not None:
            return ("mod", (found_mod,)) if is_last else ("missing", ())
        ns_dirs = [base / part for base in cur_dirs if (base / part).is_dir()]
        if not ns_dirs:
            return "missing", ()
        if is_last:
            return "ns", tuple(ns_dirs)
        cur_dirs = ns_dirs
    return "missing", ()


def _is_known_test_top_level(top: str, roots: tuple[Path, ...], tests_dir: Path) -> bool:
    if top == "tests":
        return True
    return any(
        (root / top).is_dir() or (root / f"{top}.py").is_file()
        for root in (*roots, tests_dir)
    )


def _is_repo_test_module_name(name: str, roots: tuple[Path, ...], tests_dir: Path) -> bool:
    parts = name.split(".")
    if parts[0].startswith("test_"):
        return True
    if parts[0] == "tests":
        return any(part.startswith("test_") for part in parts[1:])
    if _is_known_test_top_level(parts[0], roots, tests_dir):
        for idx, part in enumerate(parts[1:], start=1):
            if part.startswith("test_"):
                kind, _ = _resolve_pep420_module(parts[: idx + 1], roots)
                return kind != "missing"
    return False


def _non_package_dirs_under(tests_dir: Path) -> list[Path]:
    """Return nested non-package directories under ``tests_dir`` that pytest may prepend to ``sys.path``."""
    found: list[Path] = []
    stack = [tests_dir]
    while stack:
        cur = stack.pop()
        for entry in sorted(cur.iterdir()):
            if not entry.is_dir() or entry.name == "__pycache__" or entry.name.startswith("."):
                continue
            if not (entry / "__init__.py").is_file():
                found.append(entry)
                stack.append(entry)
    return found


def _relative_namespace_portions(base: Path, tests_dir: Path) -> tuple[Path, ...]:
    """Return every PEP 420 namespace portion for ``base`` across candidate roots under ``tests_dir``."""
    base_resolved = base.resolve()
    portions: list[Path] = [base]
    seen: set[Path] = {base_resolved}

    def _collect(suffix: list[str], candidate_roots: tuple[Path, ...]) -> None:
        kind, dirs = _resolve_pep420_module(suffix, candidate_roots)
        if kind == "ns" and base_resolved in {d.resolve() for d in dirs}:
            for d in dirs:
                resolved = d.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    portions.append(d)

    try:
        rel_to_tests = base_resolved.relative_to(tests_dir.resolve()).parts
    except ValueError:
        return (base,)
    nested_roots = _non_package_dirs_under(tests_dir)
    for idx in range(len(rel_to_tests)):
        suffix = list(rel_to_tests[idx:])
        ancestor = tests_dir.joinpath(*rel_to_tests[:idx])
        candidate_roots = (ancestor, tests_dir) if ancestor != tests_dir else (tests_dir,)
        _collect(suffix, candidate_roots)
        for extra_root in nested_roots:
            if extra_root != ancestor:
                _collect(suffix, (*candidate_roots, extra_root))
                _collect(suffix, (extra_root, *candidate_roots))
    return tuple(portions)


def _init_defines_non_import_attr(
    init_file: Path,
    name: str,
    *,
    roots: tuple[Path, ...],
    tests_dir: Path,
    visiting: set[Path] | None = None,
) -> bool:
    """Return True when ``__init__.py`` binds ``name`` at top level to a non-test-module attribute."""
    seen = set() if visiting is None else visiting
    resolved = init_file.resolve()
    if resolved in seen:
        return False
    seen.add(resolved)
    try:
        tree = ast.parse(init_file.read_text(encoding="utf-8"), filename=str(init_file))
    except (OSError, SyntaxError):
        return False
    init_roots = _pytest_import_roots(tests_dir, init_file)
    defined = False
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == name:
                    defined = not _is_repo_test_module_name(alias.name, init_roots, tests_dir)
        elif isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                bound = alias.asname or alias.name
                if bound != name:
                    continue
                if stmt.level > 0:
                    is_test_mod = (
                        bool(stmt.module and any(part.startswith("test_") for part in stmt.module.split(".")))
                        or (stmt.level == 1 and not stmt.module and alias.name.startswith("test_"))
                        or _alias_is_cross_test_module(
                            alias.name,
                            module=stmt.module,
                            roots=init_roots,
                            tests_dir=tests_dir,
                            source_path=init_file,
                            level=stmt.level,
                            visiting=seen,
                        )
                    )
                elif stmt.module:
                    is_test_mod = _is_repo_test_module_name(stmt.module, init_roots, tests_dir) or (
                        _is_known_test_top_level(stmt.module.split(".")[0], init_roots, tests_dir)
                        and _alias_is_cross_test_module(
                            alias.name, module=stmt.module, roots=init_roots, tests_dir=tests_dir, visiting=seen,
                        )
                    )
                else:
                    is_test_mod = True
                defined = not is_test_mod
        elif isinstance(stmt, ast.Assign):
            if any(name in _target_names(target) for target in stmt.targets):
                defined = True
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            if name in _target_names(stmt.target):
                defined = True
        elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and stmt.name == name:
            defined = True
    return defined


def _alias_is_cross_test_module(
    alias_name: str,
    *,
    module: str | None,
    roots: tuple[Path, ...],
    tests_dir: Path,
    source_path: Path | None = None,
    level: int = 0,
    visiting: set[Path] | None = None,
) -> bool:
    if not alias_name.startswith("test_"):
        return False
    if level > 0:
        if source_path is None:
            return True
        base = source_path.parent
        for _ in range(level - 1):
            base = base.parent
        rel_parts = module.split(".") if module else []
        base_roots = (base,) if (base / "__init__.py").is_file() else _relative_namespace_portions(base, tests_dir)
        kind, dirs = _resolve_pep420_module(rel_parts, base_roots)
    else:
        if not module:
            return True
        parts = module.split(".")
        if parts[0] == "tests":
            kind, dirs = _resolve_pep420_module(parts[1:], (tests_dir,))
        else:
            kind, dirs = _resolve_pep420_module(parts, roots)
    if kind in ("mod", "missing"):
        return False
    if (
        kind == "pkg"
        and len(dirs) == 1
        and _init_defines_non_import_attr(
            dirs[0] / "__init__.py", alias_name, roots=roots, tests_dir=tests_dir, visiting=visiting,
        )
    ):
        return False
    return any((d / f"{alias_name}.py").is_file() or (d / alias_name).is_dir() for d in dirs)


def _count_cross_test_imports_in_tree(
    tree: ast.AST,
    *,
    tests_dir: Path = TESTS_DIR,
    source_path: Path | None = None,
) -> int:
    import_roots = _pytest_import_roots(tests_dir, source_path)
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module and any(part.startswith("test_") for part in node.module.split(".")):
                    count += 1
                else:
                    count += sum(
                        1 for alias in node.names
                        if _alias_is_cross_test_module(
                            alias.name, module=node.module, roots=import_roots, tests_dir=tests_dir,
                            source_path=source_path, level=node.level,
                        )
                    )
            elif node.module:
                if _is_repo_test_module_name(node.module, import_roots, tests_dir):
                    count += 1
                elif _is_known_test_top_level(node.module.split(".")[0], import_roots, tests_dir):
                    count += sum(
                        1 for alias in node.names
                        if _alias_is_cross_test_module(
                            alias.name, module=node.module, roots=import_roots, tests_dir=tests_dir,
                        )
                    )
        elif isinstance(node, ast.Import):
            count += sum(1 for alias in node.names if _is_repo_test_module_name(alias.name, import_roots, tests_dir))
    return count


def _s101_violations_under(
    ruff_bin: str,
    src_dir: Path,
    *,
    config: Path = ROOT / "pyproject.toml",
    cwd: Path = ROOT,
) -> list[dict[str, Any]]:
    py_files = sorted(str(path) for path in src_dir.rglob("*.py"))
    if not py_files:
        return []
    return _ruff_violations(
        ruff_bin, "--config", str(config), "--no-force-exclude", "--ignore-noqa", "--select", "S101", *py_files,
        cwd=cwd,
    )


def _count_cross_test_imports(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _count_cross_test_imports_in_tree(tree, source_path=path)


def _ruff_violations(ruff_bin: str, *args: str, cwd: Path = ROOT) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [ruff_bin, "check", "--output-format", "json", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode in (0, 1), f"ruff invocation failed ({proc.returncode}): {proc.stderr}"
    return json.loads(proc.stdout or "[]")


def test_agent_manifest_and_mcp_template_are_valid():
    manifest_path = ROOT / ".agents" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["repository"] == "ergora"
    for entry in manifest["local_skills"]:
        assert (ROOT / entry["path"]).is_file(), entry["path"]
    assert (ROOT / manifest["glossary"]["human_doc"]).is_file()
    assert (ROOT / manifest["glossary"]["contextive_yaml"]).is_file()
    assert (ROOT / manifest["glossary"]["vale_config"]).is_file()
    assert (ROOT / manifest["deterministic_gates"]["pre_commit_config"]).is_file()
    assert (ROOT / manifest["deterministic_gates"]["ci_workflow"]).is_file()
    assert "pyright_clean_targets" in manifest["deterministic_gates"]

    mcp_path = ROOT / ".mcp.json.example"
    mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
    servers = mcp["mcpServers"]
    assert 1 <= len(servers) <= 6, f"Keep recommended MCP server count bounded: {len(servers)}"
    raw_mcp = mcp_path.read_text(encoding="utf-8").lower()
    for secret_marker in ("sk-", "ghp_", "glpat-", "bearer "):
        assert secret_marker not in raw_mcp


def test_contextive_glossary_yaml_is_valid_and_disambiguates_core_terms():
    glossary_path = ROOT / ".contextive" / "definitions.glossary.yml"
    raw_glossary = glossary_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_glossary)
    assert isinstance(data, dict) and data.get("contexts")
    terms: dict[str, str] = {}
    for context in data["contexts"]:
        for item in context.get("terms", []):
            name = item["name"].strip()
            definition = item["definition"].strip()
            assert name and definition
            terms[name] = definition
    required = {
        "Development Task",
        "Task Queue",
        "Agent Run",
        "Campaign",
        "Round",
        "Execution Job",
        "Agent Session",
        "GPU Session",
        "GPU Lease",
        "GPU Guard",
        "Workflow Definition",
        "Durable Workflow",
        "Work Unit",
        "Task Contract",
        "Acceptance Decision",
        "Successor Claim",
        "Fixed Check",
        "Handoff Packet",
        "Writeback",
        "Manifest",
        "Intent",
        "Attempt",
        "Receipt",
    }
    missing = sorted(required - set(terms))
    assert not missing, f"Missing canonical glossary terms: {missing}"
    for leak in ("TrainingCycleWorkflow", ".composition", "SO_PEERCRED"):
        assert leak not in raw_glossary, f"Glossary must stay implementation-agnostic (found {leak})"


def test_precommit_ci_and_vale_configs_are_valid():
    precommit = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    assert isinstance(precommit, dict) and precommit.get("repos")
    hook_ids = {hook["id"] for repo in precommit["repos"] for hook in repo.get("hooks", [])}
    assert {"ruff-complexity-cli", "ergora-governance-and-boundaries"}.issubset(hook_ids)

    workflow_text = (ROOT / ".github" / "workflows" / "quality-gates.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    assert isinstance(workflow, dict) and "ruff-and-governance" in workflow.get("jobs", {})
    assert workflow.get("permissions") == {"contents": "read"}
    assert "concurrency" in workflow
    pyproject_dev = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "optional-dependencies"
    ]["dev"]
    for tool_prefix in ("ruff==", "pyright=="):
        pinned = [dep for dep in pyproject_dev if dep.startswith(tool_prefix)]
        assert len(pinned) == 1 and re.search(
            rf"""(["']){re.escape(pinned[0])}\1""",
            workflow_text,
        ), f"quality-gates.yml must pin the exact same {tool_prefix}* version as pyproject.toml: {pinned}"

    groups_data = json.loads((ROOT / "scripts" / "ci" / "linux-groups.json").read_text(encoding="utf-8"))
    registered: set[str] = set()
    for group in groups_data["linux_groups"]:
        for entry in group:
            rel = entry if isinstance(entry, str) else entry["file"]
            assert (ROOT / rel).is_file(), f"linux-groups.json references missing file: {rel}"
            registered.add(rel)
    disk_tests = {f"tests/{p.name}" for p in TESTS_DIR.glob("test_*.py")}
    missing_from_ci = sorted(disk_tests - registered)
    assert not missing_from_ci, f"Unregistered tests missing from scripts/ci/linux-groups.json: {missing_from_ci}"

    vale_raw = (ROOT / ".vale.ini").read_text(encoding="utf-8")
    vale_ini = configparser.ConfigParser()
    vale_ini.read_string("[DEFAULT]\n" + vale_raw)
    assert vale_ini.defaults().get("vocab") == "Ergora"
    assert vale_ini.defaults().get("stylespath") == ".vale/styles"
    terminology = yaml.safe_load((ROOT / ".vale" / "styles" / "Ergora" / "Terminology.yml").read_text(encoding="utf-8"))
    assert terminology["extends"] == "substitution"
    assert isinstance(terminology.get("swap"), dict) and terminology["swap"]
    assert (ROOT / ".vale" / "styles" / "config" / "vocabularies" / "Ergora" / "accept.txt").is_file()
    reject_path = ROOT / ".vale" / "styles" / "config" / "vocabularies" / "Ergora" / "reject.txt"
    assert reject_path.is_file()
    reject_text = reject_path.read_text(encoding="utf-8")
    for active_term in ("Human Approval", "Acceptance Evidence", "Task Contract", "Tool Binding", "Project Policy", "record-only campaign"):
        assert active_term not in reject_text, f"Active domain term must not be rejected by Vale: {active_term}"


def test_agents_constitution_and_active_docs_stay_compact():
    agents_lines = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    assert len(agents_lines) <= 150, f"AGENTS.md should stay concise (<=150 lines), got {len(agents_lines)}"

    optional_size_caps = (
        (ROOT / "docs" / "PLAN.md", 16_000, "Active docs/PLAN.md"),
        (ROOT / "docs" / "HANDOFF.md", 6_000, "Active docs/HANDOFF.md"),
        (ROOT / "docs" / "HANDOFF.zh-CN.md", 6_000, "Active docs/HANDOFF.zh-CN.md"),
    )
    for path, limit, label in optional_size_caps:
        if path.is_file():
            size = path.stat().st_size
            assert size <= limit, f"{label} should stay <={limit} bytes to prevent context rot, got {size}"


def test_pyproject_declares_ruff_pyright_and_pytest_configuration():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_deps = pyproject["project"]["optional-dependencies"]["dev"]
    assert any(dep.startswith("ruff==") for dep in dev_deps), "Pin ruff version in pyproject.toml dev dependencies"
    assert any(dep.startswith("pyright==") for dep in dev_deps), "Pin pyright version in pyproject.toml dev dependencies"

    pytest_cfg = pyproject["tool"]["pytest"]["ini_options"]
    assert pytest_cfg["testpaths"] == ["tests"]
    assert pytest_cfg["xfail_strict"] is True
    assert "--strict-markers" in pytest_cfg["addopts"]

    ruff = pyproject["tool"]["ruff"]
    assert "src/ergora/data" in ruff["extend-exclude"]
    assert ruff["force-exclude"] is True
    selected = set(ruff["lint"]["select"])
    assert {"E", "F", "B", "I", "UP", "SIM", "RUF", "S101", "S602", "PLR1714", "PLR5501"}.issubset(selected)
    assert "PT011" in selected
    assert ruff["lint"]["flake8-pytest-style"]["raises-require-match-for"] == ["Exception", "BaseException"]
    s101_prefixes = ("S", "S1", "S10", "S101", "ALL")
    ignore_tables = (
        ruff.get("per-file-ignores", {}),
        ruff.get("extend-per-file-ignores", {}),
        ruff["lint"].get("per-file-ignores", {}),
        ruff["lint"].get("extend-per-file-ignores", {}),
    )
    s101_ignores = {
        pattern
        for table in ignore_tables
        for pattern, rules in table.items()
        if any(rule in s101_prefixes for rule in rules)
    }
    assert s101_ignores == {"tests/**/*.py"}, f"S101 may only be ignored under tests/**/*.py, got {s101_ignores}"
    assert ruff["lint"]["pylint"]["max-statements"] == 100

    pyright = pyproject["tool"]["pyright"]
    assert pyright["typeCheckingMode"] == "basic"
    assert "src/ergora" in pyright["include"]
    assert {
        "src",
    }.issubset(set(pyright.get("extraPaths", [])))


def _collect_top_level_package_edges() -> dict[str, set[str]]:
    edges: dict[str, set[str]] = defaultdict(set)

    def _record_edge(pkg: str, target: str) -> None:
        if target not in (pkg, "data") and (SRC_DIR / target).is_dir():
            edges[pkg].add(target)

    def _walk(pkg: str, cur_pkg_parts: list[str], node: ast.AST) -> None:
        if isinstance(node, ast.If) and ast.unparse(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            for branch in node.orelse:
                _walk(pkg, cur_pkg_parts, branch)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "ergora" and len(parts) >= 2:
                    _record_edge(pkg, parts[1])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                if up <= len(cur_pkg_parts):
                    base = cur_pkg_parts[: len(cur_pkg_parts) - up]
                    if node.module:
                        resolved = [*base, *node.module.split(".")]
                        if resolved:
                            _record_edge(pkg, resolved[0])
                    else:
                        for alias in node.names:
                            resolved = [*base, alias.name]
                            if resolved:
                                _record_edge(pkg, resolved[0])
            elif node.module:
                parts = node.module.split(".")
                if parts[0] == "ergora":
                    if len(parts) >= 2:
                        _record_edge(pkg, parts[1])
                    else:
                        for alias in node.names:
                            _record_edge(pkg, alias.name)
        for child in ast.iter_child_nodes(node):
            _walk(pkg, cur_pkg_parts, child)

    for path in sorted(SRC_DIR.rglob("*.py")):
        rel = path.relative_to(SRC_DIR)
        if len(rel.parts) < 2 or rel.parts[0] == "data":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        _walk(rel.parts[0], list(rel.parts[:-1]), tree)
    return edges


def _nontrivial_sccs(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    counter = [0]
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def _visit(node: str) -> None:
        indices[node] = lowlink[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(edges.get(node, set())):
            if neighbor not in indices:
                _visit(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                sccs.append(sorted(component))

    for node in nodes:
        if node not in indices:
            _visit(node)
    return sccs


def test_top_level_package_dependency_cycles_do_not_grow():
    edges = _collect_top_level_package_edges()
    assert not edges.get("storage"), f"storage package must not depend on other ergora packages: {sorted(edges['storage'])}"
    assert not edges.get("runtime"), f"runtime package must not depend on other ergora packages: {sorted(edges['runtime'])}"

    all_pkgs = sorted(
        p.name for p in SRC_DIR.iterdir() if p.is_dir() and p.name != "data" and not p.name.startswith("__")
    )
    components = [set(component) for component in _nontrivial_sccs(all_pkgs, edges)]
    scc_members = set().union(*components)
    unexpected_scc = sorted(scc_members - ALLOWED_LEGACY_SCC_PACKAGES)
    assert not unexpected_scc, f"Package(s) entered a top-level dependency cycle (2-cycle or 3+-cycle): {unexpected_scc}"

    cycle_edges = {
        (source, target)
        for component in components
        for source in component
        for target in edges.get(source, set()) & component
    }
    unexpected_edges = sorted(cycle_edges - ALLOWED_LEGACY_PACKAGE_CYCLE_EDGES)
    assert not unexpected_edges, f"New top-level package cycle edge(s) introduced: {unexpected_edges}"


def test_cross_test_import_ratchet_does_not_increase(tmp_path: Path):
    # Use an explicit fixture-backed temporary test tree so regression assertions do not depend on live repo layout.
    fake_tests = tmp_path / "tests"
    (fake_tests / "fixtures").mkdir(parents=True)
    (fake_tests / "fixtures" / "__init__.py").write_text("test_payload = {}\n", encoding="utf-8")
    (fake_tests / "fixtures" / "workflow_support.py").write_text("test_payload = {}\nleaf = 1\n", encoding="utf-8")
    (fake_tests / "fixtures" / "agents_support.py").write_text("x = 1\n", encoding="utf-8")
    (fake_tests / "fixtures" / "test_peer.py").write_text("x = 1\n", encoding="utf-8")
    (fake_tests / "sub").mkdir()
    (fake_tests / "sub" / "test_other.py").write_text("x = 1\n", encoding="utf-8")
    (fake_tests / "test_other.py").write_text("x = 1\n", encoding="utf-8")
    consumer = fake_tests / "test_consumer.py"
    consumer.write_text("", encoding="utf-8")

    allowed_snippets = (
        "from fixtures.workflow_support import leaf\n",
        "from tests.fixtures.workflow_support import test_payload\n",
        "from fixtures.workflow_support import test_payload\n",
        "from tests.fixtures import test_payload\n",
        "from fixtures import test_payload\n",
        "from tests.fixtures import agents_support as support\n",
        "import ergora.runtime.processes as processes\n",
        "import vendor.test_support as support\n",
        "from vendor.test_support import helper\n",
    )
    for snippet in allowed_snippets:
        assert _count_cross_test_imports_in_tree(ast.parse(snippet), tests_dir=fake_tests, source_path=consumer) == 0, snippet

    blocked_snippets = (
        "import test_other\n",
        "import test_other as other\n",
        "import tests.test_other as other\n",
        "import tests.sub.test_other as other\n",
        "from test_other import helper as h\n",
        "from tests.test_other import helper as h\n",
        "from tests import test_other as other\n",
        "from tests.sub import test_other as other\n",
        "import fixtures.test_peer as peer\n",
        "from fixtures import test_peer as peer\n",
        "from tests.fixtures import test_peer as peer\n",
        "from . import test_other as other\n",
        "from .sub import test_other as other\n",
        "from .test_other import helper as h\n",
        "from .sub.test_other import helper as h\n",
    )
    for snippet in blocked_snippets:
        assert _count_cross_test_imports_in_tree(ast.parse(snippet), tests_dir=fake_tests, source_path=consumer) >= 1, snippet

    # Package precedence: initialized package (`fixtures/__init__.py`) wins over sibling `fixtures.py`.
    (fake_tests / "fixtures.py").write_text("test_peer = 1\n", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from tests.fixtures import test_peer\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from tests.fixtures import test_payload\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 0

    # Nested pytest prepend import root: `tests/unit/test_consumer.py` (no `unit/__init__.py`) imports `local_helpers.test_peer`.
    nested_unit = fake_tests / "unit"
    (nested_unit / "local_helpers").mkdir(parents=True)
    (nested_unit / "local_helpers" / "__init__.py").write_text("test_data = 1\n", encoding="utf-8")
    (nested_unit / "local_helpers" / "test_peer.py").write_text("helper = 1\n", encoding="utf-8")
    nested_consumer = nested_unit / "test_consumer.py"
    nested_consumer.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from local_helpers.test_peer import helper\n"), tests_dir=fake_tests, source_path=nested_consumer,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from local_helpers import test_peer\n"), tests_dir=fake_tests, source_path=nested_consumer,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from local_helpers import test_data\n"), tests_dir=fake_tests, source_path=nested_consumer,
    ) == 0

    # Direct `test_peer` module beside a `tests/test_peer/` data dir must still be blocked.
    (fake_tests / "test_peer.py").write_text("helper = 1\n", encoding="utf-8")
    (fake_tests / "test_peer").mkdir()
    assert _count_cross_test_imports_in_tree(
        ast.parse("import test_peer\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from test_peer import helper\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 1

    # Prepended nested root takes sys.path precedence over top-level tests/ when both define `fixtures`,
    # and a regular package attribute (assigned or imported from a non-test helper) shadows a sibling `test_*.py`.
    (nested_unit / "fixtures").mkdir()
    (nested_unit / "fixtures" / "__init__.py").write_text("test_nested_shadow = {}\n", encoding="utf-8")
    (fake_tests / "fixtures" / "test_nested_shadow.py").write_text("x = 1\n", encoding="utf-8")
    (fake_tests / "fixtures" / "test_payload.py").write_text("x = 1\n", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from fixtures import test_nested_shadow\n"), tests_dir=fake_tests, source_path=nested_consumer,
    ) == 0
    assert _count_cross_test_imports_in_tree(
        ast.parse("from fixtures import test_nested_shadow\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from fixtures import test_payload\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 0
    (fake_tests / "fixtures" / "__init__.py").write_text(
        "from .workflow_support import test_payload\n", encoding="utf-8",
    )
    assert _count_cross_test_imports_in_tree(
        ast.parse("from fixtures import test_payload\n"), tests_dir=fake_tests, source_path=consumer,
    ) == 0

    # PEP 420: a regular package in lower-priority tests/ beats an earlier namespace directory,
    # while a regular module (.py) in the prepended root beats a lower-priority package.
    pep_tests = tmp_path / "pep_tests"
    (pep_tests / "unit" / "fixtures" / "helpers").mkdir(parents=True)
    (pep_tests / "unit" / "fixtures" / "helpers" / "__init__.py").write_text("", encoding="utf-8")
    (pep_tests / "fixtures" / "helpers").mkdir(parents=True)
    (pep_tests / "fixtures" / "__init__.py").write_text("", encoding="utf-8")
    (pep_tests / "fixtures" / "helpers" / "__init__.py").write_text("", encoding="utf-8")
    (pep_tests / "fixtures" / "helpers" / "test_peer.py").write_text("x = 1\n", encoding="utf-8")
    (pep_tests / "unit" / "mod_helper.py").write_text("test_payload = {}\n", encoding="utf-8")
    (pep_tests / "mod_helper").mkdir()
    (pep_tests / "mod_helper" / "__init__.py").write_text("", encoding="utf-8")
    (pep_tests / "mod_helper" / "test_payload.py").write_text("x = 1\n", encoding="utf-8")
    pep_consumer = pep_tests / "unit" / "test_consumer.py"
    pep_consumer.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from fixtures.helpers import test_peer\n"), tests_dir=pep_tests, source_path=pep_consumer,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from mod_helper import test_payload\n"), tests_dir=pep_tests, source_path=pep_consumer,
    ) == 0

    # Relative `from . import test_payload` in a regular package matches `from fixtures import test_payload`,
    # and an empty local namespace dir `vendor/` must not flag installed `vendor.test_support`.
    nested_fixture_consumer = nested_unit / "fixtures" / "test_consumer.py"
    nested_fixture_consumer.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from . import test_payload\n"), tests_dir=fake_tests, source_path=nested_fixture_consumer,
    ) == 0
    fixture_consumer = fake_tests / "fixtures" / "test_consumer.py"
    fixture_consumer.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from . import test_peer\n"), tests_dir=fake_tests, source_path=fixture_consumer,
    ) == 1
    (pep_tests / "unit" / "vendor").mkdir()
    assert _count_cross_test_imports_in_tree(
        ast.parse("from vendor.test_support import helper\n"), tests_dir=pep_tests, source_path=pep_consumer,
    ) == 0
    assert _count_cross_test_imports_in_tree(
        ast.parse("from vendor import test_support\n"), tests_dir=pep_tests, source_path=pep_consumer,
    ) == 0
    # Relative import inside a split PEP 420 namespace package searches all portions of ns.__path__.
    (pep_tests / "unit" / "shared_ns").mkdir()
    (pep_tests / "shared_ns").mkdir()
    (pep_tests / "shared_ns" / "test_peer.py").write_text("x = 1\n", encoding="utf-8")
    ns_helper = pep_tests / "unit" / "shared_ns" / "helper.py"
    ns_helper.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from . import test_peer\n"), tests_dir=pep_tests, source_path=ns_helper,
    ) == 1
    # And in the reverse direction: helper in tests/shared_ns2/ importing test_peer from tests/unit/shared_ns2/.
    (pep_tests / "shared_ns2").mkdir()
    (pep_tests / "unit" / "shared_ns2").mkdir()
    (pep_tests / "unit" / "shared_ns2" / "test_peer.py").write_text("x = 1\n", encoding="utf-8")
    ns_helper_rev = pep_tests / "shared_ns2" / "helper.py"
    ns_helper_rev.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from . import test_peer\n"), tests_dir=pep_tests, source_path=ns_helper_rev,
    ) == 1
    # And across two sibling nested pytest roots: tests/unit/shared_ns3/helper.py -> tests/integration/shared_ns3/test_peer.py.
    (pep_tests / "unit" / "shared_ns3").mkdir()
    (pep_tests / "integration" / "shared_ns3").mkdir(parents=True)
    (pep_tests / "integration" / "shared_ns3" / "test_peer.py").write_text("x = 1\n", encoding="utf-8")
    ns_helper_cross = pep_tests / "unit" / "shared_ns3" / "helper.py"
    ns_helper_cross.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from . import test_peer\n"), tests_dir=pep_tests, source_path=ns_helper_cross,
    ) == 1
    assert _count_cross_test_imports_in_tree(
        ast.parse("from shared_ns3 import test_peer\n"), tests_dir=pep_tests, source_path=ns_helper_cross,
    ) == 1
    # Absolute import inside a nested namespace helper (`tests/unit/helpers/support.py` -> `from helpers import test_peer`).
    (pep_tests / "unit" / "ns_helpers").mkdir()
    (pep_tests / "unit" / "ns_helpers" / "test_peer.py").write_text("x = 1\n", encoding="utf-8")
    ns_support = pep_tests / "unit" / "ns_helpers" / "support.py"
    ns_support.write_text("", encoding="utf-8")
    assert _count_cross_test_imports_in_tree(
        ast.parse("from ns_helpers import test_peer\n"), tests_dir=pep_tests, source_path=ns_support,
    ) == 1

    per_file: dict[str, int] = {}
    for path in sorted(TESTS_DIR.rglob("*.py")):
        count = _count_cross_test_imports(path)
        if count:
            per_file[path.relative_to(TESTS_DIR).as_posix()] = count
    total = sum(per_file.values())
    assert total <= CROSS_TEST_IMPORT_RATCHET, (
        f"Cross-test `from test_* import` count grew to {total} (ratchet={CROSS_TEST_IMPORT_RATCHET}); "
        f"move shared fixtures into tests/fixtures/ or tests/conftest.py instead: {per_file}"
    )


def test_cli_parser_and_command_handlers_stay_in_sync():
    from ergora.interfaces import cli

    def routed_commands(parser, inherited=None):
        command = parser.get_default("command") or inherited
        subparsers = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        if not subparsers:
            assert command is not None, f"Missing handler for {parser.prog}"
            return {command}
        return {
            handler
            for action in subparsers
            for name, child in action.choices.items()
            for handler in routed_commands(child, name if action.dest == "command" else command)
        }

    parser_commands = routed_commands(cli.parser())
    handler_commands = set(cli._COMMAND_HANDLERS.keys())
    assert parser_commands == handler_commands, (
        f"Parser/handler drift: parser_only={sorted(parser_commands - handler_commands)}, "
        f"handler_only={sorted(handler_commands - parser_commands)}"
    )
    assert all(callable(handler) for handler in cli._COMMAND_HANDLERS.values())


def test_review_and_autopilot_commands_are_visible_in_both_languages():
    from ergora.interfaces import cli

    def children(parser):
        group, = (action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        return group.choices

    commands = children(cli.parser())
    for parent, name in (("run", "review"), ("workflow", "autopilot")):
        group = children(commands[parent])[name]
        required = set(children(group))
        # These are operator tasks. The parser spells them import-preflight and report.
        required.update({"preflight", "aggregate"} if name == "review" else {"--adjudicate", "--adjudicate-file"})
        for root in (ROOT / "docs", ROOT / "docs/zh-CN"):
            guides = ("reference/cli.md", "review/materials.md", "operations/autopilot.md")
            text = "\n".join((root / path).read_text(encoding="utf-8") for path in guides)
            prefix = f"ergora {parent} {name}"
            rows = [line for line in text.splitlines() if line.startswith(f"| `{prefix}")]
            visible = set(re.findall(r"`([\w-]+)`", "\n".join(rows)))
            visible.update(re.findall(rf"\b{prefix} ([\w-]+)", text))
            visible.update(re.findall(r"--adjudicate(?:-file)?\b", text))
            assert not required - visible, (root, prefix, sorted(required - visible))


def test_governance_target_discovery_is_default_on_for_new_modules(tmp_path: Path):
    fake_src = tmp_path / "src" / "ergora"
    (fake_src / "new_pkg").mkdir(parents=True)
    (fake_src / "data" / "presets").mkdir(parents=True)
    (fake_src / "new_pkg" / "added.py").write_text("x = 1\n", encoding="utf-8")
    (fake_src / "new_pkg" / "exempt.py").write_text("x = 2\n", encoding="utf-8")
    (fake_src / "data" / "presets" / "ignored.py").write_text("x = 3\n", encoding="utf-8")

    discovered = _discover_src_modules(
        src_dir=fake_src,
        root=tmp_path,
        exemptions=frozenset({"src/ergora/new_pkg/exempt.py"}),
    )
    assert discovered == ("src/ergora/new_pkg/added.py",)


def test_require_tool_fails_closed_when_missing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)
    with pytest.raises(AssertionError, match="pyright binary must be installed"):
        _require_tool("pyright", "typed static gates")


def test_production_s101_gate_rejects_assert_statement(tmp_path: Path):
    ruff_bin = _require_tool("ruff", "whole-repo static gates")
    fake_src = tmp_path / "src" / "ergora"
    (fake_src / "data").mkdir(parents=True)
    (fake_src / "prod_probe.py").write_text("def check(x: int) -> None:\n    assert x > 0\n", encoding="utf-8")
    (fake_src / "noqa_probe.py").write_text("def check(x: int) -> None:\n    assert x > 0  # noqa: S101\n", encoding="utf-8")
    data_probe = fake_src / "data" / "probe.py"
    data_probe.write_text("assert True\n", encoding="utf-8")
    local_cfg = tmp_path / "ruff.toml"
    local_cfg.write_text('extend-exclude = ["src/ergora/data"]\nforce-exclude = true\n', encoding="utf-8")
    # Prove force-exclude hides data/probe.py when --no-force-exclude is absent.
    excluded_check = _ruff_violations(
        ruff_bin, "--config", str(local_cfg), "--select", "S101", str(data_probe), cwd=tmp_path,
    )
    assert not excluded_check, f"Fixture config must exclude data/probe.py under force-exclude, got {excluded_check}"
    violations = _s101_violations_under(ruff_bin, fake_src, config=local_cfg, cwd=tmp_path)
    reported = {Path(v["filename"]).resolve().relative_to(fake_src.resolve()).as_posix() for v in violations if v["code"] == "S101"}
    assert reported == {"prod_probe.py", "noqa_probe.py", "data/probe.py"}, (
        f"Expected S101 across root, noqa-suppressed, and data/, got {violations}"
    )

    # Complexity checks on explicit targets also pass --no-force-exclude (e.g. src/ergora/build/steps.py).
    (fake_src / "build").mkdir(parents=True)
    build_probe = fake_src / "build" / "probe.py"
    build_probe.write_text(
        "def too_many(a, b, c, d, e, f):\n    return a + b + c + d + e + f\n",
        encoding="utf-8",
    )
    build_cfg = tmp_path / "build_ruff.toml"
    build_cfg.write_text('extend-exclude = ["build"]\nforce-exclude = true\n', encoding="utf-8")
    assert not _ruff_violations(
        ruff_bin, "--config", str(build_cfg), "--extend-select", "PLR0913", str(build_probe), cwd=tmp_path,
    )
    build_viols = _ruff_violations(
        ruff_bin, "--config", str(build_cfg), "--no-force-exclude", "--extend-select", "PLR0913", str(build_probe),
        cwd=tmp_path,
    )
    assert any(v["code"] == "PLR0913" for v in build_viols), build_viols

    undeclared = tmp_path / "undeclared.py"
    undeclared.write_text("import undeclared_sdk\n", encoding="utf-8")
    assert not _imports_optional_extra(undeclared)


def test_whole_repo_ruff_ratchet_and_clean_targets():
    ruff_bin = _require_tool("ruff", "whole-repo static gates")

    assert len(LEGACY_COMPLEXITY_EXEMPTIONS) == LEGACY_COMPLEXITY_EXEMPTION_MAX, (
        f"LEGACY_COMPLEXITY_EXEMPTIONS count ({len(LEGACY_COMPLEXITY_EXEMPTIONS)}) must match "
        f"LEGACY_COMPLEXITY_EXEMPTION_MAX ({LEGACY_COMPLEXITY_EXEMPTION_MAX}); lower the ratchet when cleaning files"
    )
    missing_exempt = sorted(rel for rel in LEGACY_COMPLEXITY_EXEMPTIONS if not (ROOT / rel).is_file())
    assert not missing_exempt, f"Remove nonexistent files from LEGACY_COMPLEXITY_EXEMPTIONS: {missing_exempt}"

    repo_violations = _ruff_violations(ruff_bin, "src/ergora", "tests", "examples")
    assert not repo_violations, (
        "Whole-repo Ruff deep rules (including production S101) must stay at 0 violations: "
        + ", ".join(f"{v['filename']}:{v['location']['row']} {v['code']}" for v in repo_violations[:10])
    )

    all_src_s101 = _s101_violations_under(ruff_bin, SRC_DIR)
    assert not all_src_s101, (
        "Production S101 must stay at 0 violations across all of src/ergora (including data/): "
        + ", ".join(f"{v['filename']}:{v['location']['row']} {v['code']}" for v in all_src_s101[:10])
    )

    complexity_violations = _ruff_violations(
        ruff_bin,
        "--no-force-exclude",
        "--extend-select",
        "C901,PLR0911,PLR0912,PLR0913,PLR0915",
        *CLEAN_COMPLEXITY_TARGETS,
    )
    # Former file-wide exemptions follow the exact functions and diagnostics that remain.
    # Any new finding fails, and an improvement requires lowering or removing its entry.
    caps = json.loads((TESTS_DIR / "architecture/complexity_ratchet.json").read_bytes())
    measured = defaultdict(dict)
    for violation in complexity_violations:
        path = Path(violation["filename"])
        location = violation["location"]
        line = path.read_text(encoding="utf-8").splitlines()[location["row"] - 1]
        symbol = line[location["column"] - 1:violation["end_location"]["column"] - 1]
        key = f"{path.resolve().relative_to(SRC_DIR.resolve()).as_posix()}:{symbol}"
        metric = re.search(r"\((\d+) > \d+\)$", violation["message"])
        assert metric and violation["code"] not in measured[key], violation
        measured[key][violation["code"]] = int(metric[1])
    assert dict(measured) == caps

    exempt_violations = _ruff_violations(
        ruff_bin,
        "--no-force-exclude",
        "--extend-select",
        "C901,PLR0911,PLR0912,PLR0913,PLR0915",
        *sorted(LEGACY_COMPLEXITY_EXEMPTIONS),
    )
    complexity_codes = frozenset({"C901", "PLR0911", "PLR0912", "PLR0913", "PLR0915"})
    still_violating = {
        Path(v["filename"]).resolve().relative_to(ROOT.resolve()).as_posix()
        for v in exempt_violations
        if v.get("code") in complexity_codes
    }
    stale_exemptions = sorted(LEGACY_COMPLEXITY_EXEMPTIONS - still_violating)
    assert not stale_exemptions, (
        f"Cleaned module(s) must be removed from LEGACY_COMPLEXITY_EXEMPTIONS to lock the ratchet: {stale_exemptions}"
    )


def test_pyright_clean_targets():
    pyright_bin = _require_tool("pyright", "Pyright clean typed gates")
    missing_exempt = sorted(rel for rel in PYRIGHT_OPTIONAL_EXTRA_EXEMPTIONS if not (ROOT / rel).is_file())
    assert not missing_exempt, f"Remove nonexistent files from PYRIGHT_OPTIONAL_EXTRA_EXEMPTIONS: {missing_exempt}"
    non_optional = sorted(rel for rel in PYRIGHT_OPTIONAL_EXTRA_EXEMPTIONS if not _imports_optional_extra(ROOT / rel))
    assert not non_optional, (
        f"Core-only module(s) without optional-extra imports must not be exempted from Pyright: {non_optional}"
    )
    proc = subprocess.run(
        [pyright_bin, "--pythonpath", sys.executable, "--outputjson", *PYRIGHT_CLEAN_TARGETS],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode in (0, 1), f"pyright invocation failed ({proc.returncode}): {proc.stderr}"
    report = json.loads(proc.stdout)
    diagnostics = [d for d in report.get("generalDiagnostics", []) if d.get("severity") == "error"]
    assert not diagnostics, (
        "Pyright clean targets must stay at 0 errors: "
        + ", ".join(f"{Path(d['file']).name}:{d['range']['start']['line'] + 1} {d['message']}" for d in diagnostics[:10])
    )


def test_pyright_standard_targets():
    pyright_bin = _require_tool("pyright", "Pyright standard typed gates")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    settings = pyproject["tool"]["pyright"]
    extra_paths = [str(ROOT / rel) for rel in settings.get("extraPaths", [])]
    config = {
        "pythonVersion": settings["pythonVersion"],
        "pythonPlatform": settings["pythonPlatform"],
        "typeCheckingMode": "standard",
        "extraPaths": extra_paths,
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as handle:
        config_path = Path(handle.name)
        json.dump(config, handle)
    try:
        proc = subprocess.run(
            [
                pyright_bin,
                "-p",
                str(config_path),
                "--pythonpath",
                sys.executable,
                "--outputjson",
                *(str(ROOT / rel) for rel in PYRIGHT_STANDARD_TARGETS),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        config_path.unlink(missing_ok=True)
    assert proc.returncode in (0, 1), f"pyright standard invocation failed ({proc.returncode}): {proc.stderr}"
    report = json.loads(proc.stdout)
    diagnostics = [d for d in report.get("generalDiagnostics", []) if d.get("severity") == "error"]
    assert not diagnostics, (
        "Pyright standard targets must stay at 0 errors: "
        + ", ".join(f"{Path(d['file']).name}:{d['range']['start']['line'] + 1} {d['message']}" for d in diagnostics[:10])
    )


def _iter_scan_files(root: Path) -> list[Path]:
    """Return tracked files when inside a Git repository, otherwise all regular files."""
    if (root / ".git").exists() and shutil.which("git"):
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0:
            files: list[Path] = []
            for raw in proc.stdout.split(b"\x00"):
                if not raw:
                    continue
                candidate = root / raw.decode("utf-8")
                if candidate.is_file():
                    files.append(candidate)
            return sorted(files)
    return sorted(p for p in root.rglob("*") if p.is_file())


_NEUTRAL_HOME_NAMES = ('USER', 'user', 'alice', 'bob', 'operator', 'execution', 'runner', 'example')
_HOME_NAMES = '|'.join(_NEUTRAL_HOME_NAMES)
_UNIX_HOME = r'(?<![A-Za-z0-9_-])/(?:home|Users|root)/' + rf'(?!(?:{_HOME_NAMES})/)[\w.-]+/'
_WINDOWS_SEPARATOR = r'\\+'
_WINDOWS_HOME = (
    r'(?:[A-Za-z]:|\\{2,}[^\\/\s]+)' + _WINDOWS_SEPARATOR + r'(?i:Users)' + _WINDOWS_SEPARATOR
    + rf'(?!(?:{_HOME_NAMES}){_WINDOWS_SEPARATOR})[^\\/<>:"|?*\r\n]+' + _WINDOWS_SEPARATOR
)
_PUBLIC_HYGIENE_RULES = {
    'internal-tracking-id': re.compile(r'\b(?:W(?:[6-9]|[1-9]\d+)-[DPCE]\d+|P[12]-D\d+)\b'),
    'unix-personal-home': re.compile(_UNIX_HOME),
    'windows-personal-home': re.compile(_WINDOWS_HOME),
}


def _scan_locations(path: Path, rel: str):
    yield f"{rel} [path]", rel
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                member = entry.filename
                yield f"{rel}!{member} [path]", member
                try:
                    yield f"{rel}!{member}", archive.read(entry).decode("utf-8")
                except UnicodeDecodeError:
                    continue
    else:
        try:
            yield rel, path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return


def _scan_tree_for_patterns(
    root: Path,
    patterns: dict[str, re.Pattern[str]],
    *,
    skip_rel_prefixes: tuple[str, ...] = (),
    rule_ids_only: bool = False,
) -> list[str]:
    """Scan UTF-8 content, relative paths, and archive members with the same rules."""
    hits = []
    for path in _iter_scan_files(root):
        rel = path.relative_to(root).as_posix()
        if rel.startswith((".git/", ".venv", "__pycache__/", *skip_rel_prefixes)):
            continue
        for location, value in _scan_locations(path, rel):
            for rule_id, pattern in patterns.items():
                if pattern.search(value):
                    hits.append(rule_id if rule_ids_only else f"{location} ({rule_id})")
    return sorted(set(hits)) if rule_ids_only else hits


def _confidential_rules(path: Path) -> dict[str, re.Pattern[str]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        pytest.fail("External confidentiality rule file is unreadable", pytrace=False)
    rules = {}
    for number, line in enumerate(lines, start=1):
        expression = line.strip()
        if expression and not expression.startswith("#"):
            rule_id = f"external-line-{number}"
            try:
                rules[rule_id] = re.compile(expression, re.IGNORECASE)
            except re.error:
                pytest.fail(f"Invalid confidentiality rule: {rule_id}", pytrace=False)
    if not rules:
        pytest.fail("External confidentiality rule file must define at least one regex", pytrace=False)
    return rules


def test_hygiene_scanner_checks_content_and_paths_without_disclosing_confidential_rules(tmp_path: Path):
    probe = tmp_path / "probe"
    probe.mkdir()
    sentinel = "SYNTHETIC-FORBIDDEN-TOKEN-42"
    (probe / "plain.txt").write_text(f"prefix {sentinel} suffix\n", encoding="utf-8")
    (probe / f"{sentinel}.md").write_text("clean content\n", encoding="utf-8")
    with zipfile.ZipFile(probe / "nested.zip", "w") as archive:
        archive.writestr("inner/doc.md", f"hidden {sentinel} entry\n")
        archive.writestr(f"inner/{sentinel}.txt", "clean inner content\n")
    rules = tmp_path / "private-rules.txt"
    rules.write_text(f"# test rule\n{sentinel.lower()}\n", encoding="utf-8")
    patterns = _confidential_rules(rules)
    assert set(_scan_tree_for_patterns(probe, patterns)) == {
        "nested.zip!inner/doc.md (external-line-2)", f"nested.zip!inner/{sentinel}.txt [path] (external-line-2)",
        "plain.txt (external-line-2)", f"{sentinel}.md [path] (external-line-2)",
    }
    assert _scan_tree_for_patterns(probe, patterns, rule_ids_only=True) == ["external-line-2"]
    rules.write_text(f"{sentinel}[", encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match=r"^Invalid confidentiality rule: external-line-1$"):
        _confidential_rules(rules)


@pytest.mark.parametrize(("name", "forbidden"), [
    ("synthetic-person", True), ("synthetic user", True), ("user.name", True),
    *[(name, False) for name in _NEUTRAL_HOME_NAMES],
])
def test_hygiene_personal_home_rules(name, forbidden):
    for volume in ("C:", "z:", r"\\example-host"):
        for separator in ("\\", "\\\\"):
            path = separator.join((volume, "Users", name, "private.txt"))
            assert bool(_PUBLIC_HYGIENE_RULES["windows-personal-home"].search(path)) == forbidden
    if " " not in name:
        for directory in ("home", "Users", "root"):
            path = "/".join(("", directory, name, "private.txt"))
            assert bool(_PUBLIC_HYGIENE_RULES["unix-personal-home"].search(path)) == forbidden


@pytest.mark.parametrize(("prefix", "number", "suffix", "forbidden"), [
    ("W", "6", "D1", True), ("W", "9", "P20", True), ("W", "10", "C2", True), ("W", "123", "E99", True),
    ("W", "5", "D1", False), ("W", "06", "D1", False), ("W", "12", "G20", False), ("W", "11", "D20a", False),
    ("AW", "12", "E3", False),
])
def test_hygiene_tracking_id_rule(prefix, number, suffix, forbidden):
    value = f"{prefix}{number}-{suffix}"
    assert bool(_PUBLIC_HYGIENE_RULES["internal-tracking-id"].search(value)) == forbidden


def test_repository_hygiene_and_external_confidentiality_gate():
    patterns_env = os.environ.get("ERGORA_CONFIDENTIAL_PATTERNS_FILE", "").strip()
    if patterns_env:
        external_patterns = _confidential_rules(Path(patterns_env))
        confidential_hits = _scan_tree_for_patterns(
            ROOT, external_patterns, skip_rel_prefixes=(".ergora/",), rule_ids_only=True,
        )
        if confidential_hits:
            pytest.fail(f"Confidential pattern leak(s) detected: {', '.join(confidential_hits)}", pytrace=False)

    hygiene_hits = _scan_tree_for_patterns(
        ROOT, _PUBLIC_HYGIENE_RULES, skip_rel_prefixes=(".ergora/",), rule_ids_only=bool(patterns_env),
    )
    assert not hygiene_hits, f"Repository public hygiene gate failed: {hygiene_hits[:10]}"

    oversized_html = [
        p.relative_to(ROOT).as_posix()
        for p in _iter_scan_files(ROOT)
        if p.relative_to(ROOT).as_posix().startswith("docs/")
        and p.suffix.lower() == ".html"
        and p.stat().st_size > 1_048_576
    ]
    assert not oversized_html, f"Oversized (>1 MiB) committed HTML archive(s) under docs/: {oversized_html}"


_DOC_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_DOC_LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)]+)\)")
_DOC_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
_DOC_FALLBACK_RE = re.compile(r"[（(]\s*(?:English|英文|Chinese source)\s*[）)]", re.IGNORECASE)


def _gfm_heading_slug(heading: str) -> str:
    text = re.sub(r"\s+#+\s*$", "", heading.strip())
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = text.replace("`", "").replace("*", "").lower()
    return "".join(ch for ch in text if ch.isalnum() or ch in (" ", "-", "_")).replace(" ", "-")


def _markdown_heading_slugs(path: Path, cache: dict[Path, set[str]]) -> set[str]:
    if path in cache:
        return cache[path]
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _DOC_HEADING_RE.match(line)
        if match:
            base = _gfm_heading_slug(match.group(1))
            if base in counts:
                counts[base] += 1
                slugs.add(f"{base}-{counts[base]}")
            else:
                counts[base] = 0
                slugs.add(base)
    cache[path] = slugs
    return slugs


def _markdown_heading_counts(path: Path) -> tuple[int, ...]:
    """Count each Markdown heading level outside fenced code blocks."""
    counts = [0] * 6
    fence = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            run, tail = marker.groups()
            if not fence:
                fence = run
            elif run.startswith(fence) and not tail.strip():
                fence = ""
        elif not fence and (heading := re.match(r"^ {0,3}(#{1,6})\s+", line)):
            counts[len(heading[1]) - 1] += 1
    return tuple(counts)


def _is_zh_doc(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    return rel in ("README.zh-CN.md", "docs/README.zh-CN.md") or rel.startswith("docs/zh-CN/")


def _check_doc_links(
    path: Path,
    heading_cache: dict[Path, set[str]],
    broken_files: list[str],
    broken_anchors: list[str],
    zh_to_en_leaks: list[str],
) -> None:
    is_zh = _is_zh_doc(path)
    rel_src = path.relative_to(ROOT).as_posix()
    in_fence = False
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for text, raw_target in _DOC_LINK_RE.findall(line):
            target = raw_target.strip()
            if target.startswith(("http://", "https://", "mailto:", "data:")):
                continue
            rel_part, frag = target.split("#", 1) if "#" in target else (target, "")
            dest = path if not rel_part else (path.parent / unquote(rel_part)).resolve()
            if not dest.exists():
                broken_files.append(f"{rel_src}:{idx}: [{text}]({target})")
                continue
            if is_zh and idx > 6 and dest.is_file():
                try:
                    dest_rel = dest.relative_to(ROOT.resolve()).as_posix()
                except ValueError:
                    dest_rel = ""
                if (
                    dest_rel.startswith("docs/")
                    and not dest_rel.startswith("docs/zh-CN/")
                    and dest_rel != "docs/README.zh-CN.md"
                ):
                    zh_to_en_leaks.append(f"{rel_src}:{idx}: [{text}]({target}) -> {dest_rel}")
            if frag and dest.is_file() and dest.suffix == ".md" and not re.match(r"^L\d+(-L\d+)?$", frag):
                slug = unquote(frag).lower()
                if slug not in _markdown_heading_slugs(dest, heading_cache):
                    broken_anchors.append(f"{rel_src}:{idx}: [{text}]({target})")


def test_bilingual_documentation_parity_purity_and_links():
    docs_dir = ROOT / "docs"
    en_docs = sorted(
        p.relative_to(docs_dir).as_posix()
        for p in docs_dir.rglob("*.md")
        if not p.relative_to(docs_dir).as_posix().startswith(("zh-CN/", "coordination/"))
        and p.relative_to(docs_dir).as_posix() != "README.zh-CN.md"
    )
    zh_docs = sorted(
        p.relative_to(docs_dir).as_posix()
        for p in docs_dir.rglob("*.md")
        if p.relative_to(docs_dir).as_posix().startswith("zh-CN/")
        or p.relative_to(docs_dir).as_posix() == "README.zh-CN.md"
    )

    missing_zh = [r for r in en_docs if ("README.zh-CN.md" if r == "README.md" else f"zh-CN/{r}") not in zh_docs]
    extra_zh = [r for r in zh_docs if ("README.md" if r == "README.zh-CN.md" else r.removeprefix("zh-CN/")) not in en_docs]
    assert not missing_zh, f"English docs missing Simplified Chinese counterparts: {missing_zh}"
    assert not extra_zh, f"Chinese docs without English counterparts: {extra_zh}"
    assert (ROOT / "README.md").is_file() and (ROOT / "README.zh-CN.md").is_file()

    en_files = [ROOT / "README.md", *(docs_dir / r for r in en_docs)]
    zh_files = [ROOT / "README.zh-CN.md", *(docs_dir / r for r in zh_docs)]
    example_readmes = sorted((ROOT / "examples").rglob("README.md"))

    en_cjk: list[str] = []
    missing_en_switcher: list[str] = []
    for path in [*en_files, *example_readmes]:
        rel = path.relative_to(ROOT).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        is_example = rel.startswith("examples/")
        if not is_example and "[简体中文](" not in "\n".join(lines[:6]):
            missing_en_switcher.append(rel)
        for idx, line in enumerate(lines, 1):
            if idx <= 6 and "[简体中文](" in line:
                continue
            if _DOC_CJK_RE.search(line):
                en_cjk.append(f"{rel}:{idx}: {line[:80]}")

    zh_fallback: list[str] = []
    zh_english_prose: list[str] = []
    missing_zh_switcher: list[str] = []
    for path in zh_files:
        rel = path.relative_to(ROOT).as_posix()
        lines = path.read_text(encoding="utf-8").splitlines()
        if "[English](" not in "\n".join(lines[:6]):
            missing_zh_switcher.append(rel)
        in_fence = False
        for idx, line in enumerate(lines, 1):
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if _DOC_FALLBACK_RE.search(line):
                zh_fallback.append(f"{rel}:{idx}: {line[:80]}")
            if idx <= 6 and ("[English](" in line or "badge.svg" in line or "shields.io" in line):
                continue
            cleaned = re.sub(r"`[^`]*`", "", line)
            cleaned = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", cleaned)
            cleaned = re.sub(r"\[([^\]]*)\]\([^)]+\)", r"\1", cleaned)
            cleaned = re.sub(r"https?://\S+", "", cleaned)
            if not _DOC_CJK_RE.search(cleaned) and len(re.findall(r"\b[A-Za-z]{3,}\b", cleaned)) >= 8:
                zh_english_prose.append(f"{rel}:{idx}: {line[:90]}")

    heading_mismatches = [
        f"{en_path.relative_to(ROOT).as_posix()} {_markdown_heading_counts(en_path)} != "
        f"{zh_path.relative_to(ROOT).as_posix()} {_markdown_heading_counts(zh_path)}"
        for en_path, zh_path in [
            (ROOT / "README.md", ROOT / "README.zh-CN.md"),
            *(
                (docs_dir / rel, docs_dir / ("README.zh-CN.md" if rel == "README.md" else f"zh-CN/{rel}"))
                for rel in en_docs
            ),
        ]
        if _markdown_heading_counts(en_path) != _markdown_heading_counts(zh_path)
    ]

    heading_cache: dict[Path, set[str]] = {}
    broken_files: list[str] = []
    broken_anchors: list[str] = []
    zh_to_en_leaks: list[str] = []
    for path in [*en_files, *zh_files, *example_readmes]:
        _check_doc_links(path, heading_cache, broken_files, broken_anchors, zh_to_en_leaks)

    assert not missing_en_switcher, f"English docs missing top [简体中文] switcher: {missing_en_switcher}"
    assert not missing_zh_switcher, f"Chinese docs missing top [English] switcher: {missing_zh_switcher}"
    assert not heading_mismatches, f"EN/ZH heading-level count mismatch: {heading_mismatches[:10]}"
    assert not en_cjk, f"Non-switcher CJK text found in English docs: {en_cjk[:10]}"
    assert not zh_fallback, f"English fallback label found in Chinese docs: {zh_fallback[:10]}"
    assert not zh_english_prose, f"Untranslated English prose found in Chinese docs: {zh_english_prose[:10]}"
    assert not zh_to_en_leaks, f"Chinese docs linking to English counterparts: {zh_to_en_leaks[:10]}"
    assert not broken_files, f"Broken relative documentation links: {broken_files[:10]}"
    assert not broken_anchors, f"Broken markdown #anchor links: {broken_anchors[:10]}"


_FORBIDDEN_UI_MEDIA_EXTS = frozenset({".gif", ".webp", ".png", ".jpg", ".jpeg", ".bmp", ".ico", ".mp4", ".webm", ".mov"})
_EXTERNAL_WEB_REF_RE = re.compile(
    r"""(?:src|href|xlink:href)\s*=\s*["'](?:https?:)?//|@import\s+(?:url\()?["']?(?:https?:)?//|url\(\s*["']?(?:https?:)?//""",
    re.IGNORECASE,
)
_JS_XSS_SINK_RE = re.compile(
    r"\.(?:innerHTML|outerHTML|insertAdjacentHTML)\b|\bdocument\.write\s*\(|\beval\s*\(|\bnew\s+Function\s*\("
)
_HTML_INLINE_HANDLER_RE = re.compile(r"""\son[a-z]+\s*=""", re.IGNORECASE)


def test_core_dependencies_stay_minimal_and_tui_remains_optional():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = pyproject["project"]["dependencies"]
    dep_names = {re.split(r"[<>=!~;\s\[]", dep, maxsplit=1)[0].lower() for dep in core_deps}
    assert dep_names == {"pyyaml", "jsonschema"}, (
        f"Core [project].dependencies must stay minimal (PyYAML + jsonschema only); got {sorted(dep_names)}"
    )


def test_cli_non_tty_and_json_output_stay_clean_without_ansi(tmp_path: Path):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    bare = subprocess.run(
        [sys.executable, "-m", "ergora"],
        cwd=ROOT,
        env=env,
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert bare.returncode == 2, f"Bare non-TTY `ergora` must keep exit code 2, got {bare.returncode}"
    assert "\x1b" not in bare.stdout and "\x1b" not in bare.stderr, "Non-TTY bare CLI must not emit ANSI escapes"

    tools = subprocess.run(
        [sys.executable, "-m", "ergora", "--home", str(tmp_path / "control"), "tools", "list"],
        cwd=ROOT,
        env=env,
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert tools.returncode == 0, f"`ergora tools list` failed: {tools.stderr}"
    assert "\x1b" not in tools.stdout and "\x1b" not in tools.stderr, "JSON CLI output must contain 0 ANSI escapes"
    parsed = json.loads(tools.stdout)
    assert isinstance(parsed, dict) and "inspector" in parsed


def test_console_assets_contain_no_third_party_media_or_external_cdn():
    console_dir = SRC_DIR / "data" / "console"
    interfaces_dir = SRC_DIR / "interfaces"

    forbidden_media = [
        p.relative_to(ROOT).as_posix()
        for base in (console_dir, interfaces_dir)
        for p in sorted(base.rglob("*"))
        if p.is_file() and p.suffix.lower() in _FORBIDDEN_UI_MEDIA_EXTS
    ]
    assert not forbidden_media, f"Do not commit raster/video third-party media in UI assets: {forbidden_media}"

    external_cdn: list[str] = []
    for path in sorted(console_dir.glob("*")):
        if path.is_file() and path.suffix.lower() in {".html", ".css", ".svg", ".js"}:
            text = path.read_text(encoding="utf-8")
            if _EXTERNAL_WEB_REF_RE.search(text):
                external_cdn.append(path.relative_to(ROOT).as_posix())
    assert not external_cdn, f"Console assets must stay 100% offline with zero external CDN refs: {external_cdn}"

    xss_sinks: list[str] = []
    for path in sorted(console_dir.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        if _JS_XSS_SINK_RE.search(text):
            xss_sinks.append(path.relative_to(ROOT).as_posix())
    assert not xss_sinks, f"First-party console JS must avoid unsafe DOM/code sinks: {xss_sinks}"


def test_console_html_declares_obsidian_studio_shell_and_preserves_contract_hooks():
    index_html = (SRC_DIR / "data" / "console" / "index.html").read_text(encoding="utf-8")
    assert 'data-theme="obsidian"' in index_html, "Console must default to Obsidian Dark theme"
    assert not _HTML_INLINE_HANDLER_RE.search(index_html), "index.html must contain zero inline JS event handlers (CSP)"
    assert 'src="/assets/favicon.svg"' in index_html, "Brand icon must default to built-in favicon.svg (zero 404)"
    assert "Goal Mode · 只读" in index_html, "Goal Mode HUD must start in honest read-only state"

    required_tabs = (
        "overview",
        "tools",
        "issues",
        "memory",
        "skills",
        "retrospectives",
        "research",
        "definitions",
    )
    for tab in required_tabs:
        assert f'data-tab="{tab}"' in index_html, f"Missing original console navigation tab: {tab}"

    required_hooks = (
        'class="activity-rail"',
        'id="project-select"',
        'id="main"',
        'id="notice"',
        'id="dialog"',
        'id="drawer"',
        'id="command-palette"',
        'id="goal-hud-btn"',
    )
    for hook in required_hooks:
        assert hook in index_html, f"Missing Obsidian Studio DOM hook: {hook}"


_CORE_CONCEPT_SLUGS = (
    "projects-and-workspaces",
    "agents-and-resources",
    "compositions-and-manifests",
    "permissions-and-grants",
    "proposals-execution-and-gates",
    "goal-mode-and-recovery",
)


class _MkDocsSafeLoader(yaml.SafeLoader):
    """Safe YAML loader that ignores MkDocs Material ``!!python/`` tags."""


_MkDocsSafeLoader.add_multi_constructor(
    "tag:yaml.org,2002:python/",
    lambda _loader, _suffix, _node: None,
)


def _collect_mkdocs_nav_targets(node: Any) -> list[str]:
    targets: list[str] = []
    if isinstance(node, str) and node.endswith(".md") and not node.startswith(("http://", "https://")):
        targets.append(node)
    elif isinstance(node, list):
        for item in node:
            targets.extend(_collect_mkdocs_nav_targets(item))
    elif isinstance(node, dict):
        for value in node.values():
            targets.extend(_collect_mkdocs_nav_targets(value))
    return targets


def _validate_mkdocs_assets_and_hooks(config: dict[str, Any], docs_dir: Path) -> None:
    theme_raw = config.get("theme")
    theme: dict[str, Any] = theme_raw if isinstance(theme_raw, dict) else {}
    raw_assets: list[str] = []
    for key in ("logo", "favicon"):
        val = theme.get(key)
        if isinstance(val, str):
            raw_assets.append(val)
    extra_css = config.get("extra_css")
    if isinstance(extra_css, list):
        raw_assets.extend(item for item in extra_css if isinstance(item, str))

    for asset in raw_assets:
        assert not asset.startswith(("http://", "https://", "//")), f"External docs site asset forbidden: {asset}"
        asset_path = docs_dir / asset
        assert asset_path.is_file(), f"mkdocs.yml references missing docs asset: {asset}"
        if asset_path.suffix.lower() in {".css", ".svg"}:
            assert not _EXTERNAL_WEB_REF_RE.search(asset_path.read_text(encoding="utf-8")), (
                f"Docs site asset must not reference external CDNs: {asset}"
            )

    hooks = config.get("hooks")
    if isinstance(hooks, list):
        for hook in hooks:
            if isinstance(hook, str):
                assert (ROOT / hook).is_file(), f"mkdocs.yml references missing hook script: {hook}"


def _load_mkdocs_yaml(mkdocs_path: Path) -> Any:
    loader = _MkDocsSafeLoader(mkdocs_path.read_text(encoding="utf-8"))
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _validate_mkdocs_config(mkdocs_path: Path, docs_dir: Path) -> None:
    loaded = _load_mkdocs_yaml(mkdocs_path)
    assert isinstance(loaded, dict), "mkdocs.yml must load as a YAML mapping"
    nav_targets = _collect_mkdocs_nav_targets(loaded.get("nav"))
    assert nav_targets, "mkdocs.yml nav must list Markdown documentation pages"

    missing_en: list[str] = []
    missing_zh: list[str] = []
    for target in nav_targets:
        if not (docs_dir / target).is_file():
            missing_en.append(target)
            continue
        if target in {"README.md", "index.md"}:
            if not (docs_dir / "README.zh-CN.md").is_file():
                missing_zh.append("README.zh-CN.md")
        elif (
            not target.startswith("zh-CN/")
            and target != "README.zh-CN.md"
            and not (docs_dir / "zh-CN" / target).is_file()
        ):
            missing_zh.append(f"zh-CN/{target}")

    assert not missing_en, f"mkdocs.yml nav points to missing EN pages: {missing_en}"
    assert not missing_zh, f"mkdocs.yml nav pages missing ZH counterparts: {missing_zh}"
    for slug in _CORE_CONCEPT_SLUGS:
        assert f"concepts/{slug}.md" in nav_targets, f"mkdocs.yml nav missing concept page: concepts/{slug}.md"
    _validate_mkdocs_assets_and_hooks(loaded, docs_dir)


def test_docs_concepts_and_mkdocs_navigation_integrity():
    docs_dir = ROOT / "docs"
    en_index = (docs_dir / "README.md").read_text(encoding="utf-8")
    zh_index = (docs_dir / "README.zh-CN.md").read_text(encoding="utf-8")

    for slug in _CORE_CONCEPT_SLUGS:
        en_rel = f"concepts/{slug}.md"
        zh_rel = f"zh-CN/concepts/{slug}.md"
        assert (docs_dir / en_rel).is_file(), f"Missing Core Concept EN page: {en_rel}"
        assert (docs_dir / zh_rel).is_file(), f"Missing Core Concept ZH page: {zh_rel}"
        assert en_rel in en_index, f"docs/README.md missing link to {en_rel}"
        assert zh_rel in zh_index, f"docs/README.zh-CN.md missing link to {zh_rel}"

    mkdocs_path = ROOT / "mkdocs.yml"
    if mkdocs_path.is_file():
        _validate_mkdocs_config(mkdocs_path, docs_dir)


def _is_private_symbol(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_ergora_module_path(parts: list[str], src_dir: Path) -> bool:
    if len(parts) < 2 or parts[0] != "ergora":
        return False
    target = src_dir.joinpath(*parts[1:])
    return target.with_suffix(".py").is_file() or target.is_dir()


def _mangle_name(name: str, class_name: str | None) -> str:
    if class_name and name.startswith("__") and not name.endswith("__"):
        stripped = class_name.lstrip("_")
        if stripped:
            return f"_{stripped}{name}"
    return name


def _target_names(node: ast.AST, class_name: str | None = None) -> set[str]:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return {_mangle_name(node.id, class_name)}
    if isinstance(node, ast.Tuple | ast.List):
        names: set[str] = set()
        for elt in node.elts:
            names.update(_target_names(elt, class_name))
        return names
    if isinstance(node, ast.Starred):
        return _target_names(node.value, class_name)
    return set()


def _function_param_names(args: ast.arguments, class_name: str | None = None) -> set[str]:
    names = {_mangle_name(arg.arg, class_name) for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(_mangle_name(args.vararg.arg, class_name))
    if args.kwarg is not None:
        names.add(_mangle_name(args.kwarg.arg, class_name))
    return names


def _import_bindings_and_violations(
    node: ast.Import | ast.ImportFrom,
    *,
    src_pkg: str,
    cur_pkg_parts: list[str],
    src_dir: Path,
) -> tuple[list[tuple[str, str | None]], list[tuple[int, str]]]:
    """Return ``([(bound_name, ergora_module_path_or_None), ...], violations)`` for one import statement."""
    bound: list[tuple[str, str | None]] = []
    viols: list[tuple[int, str]] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            local = alias.asname or parts[0]
            if parts[0] != "ergora":
                bound.append((local, None))
                continue
            if not alias.asname:
                bound.append(("ergora", "ergora"))
            if len(parts) == 1:
                if alias.asname:
                    bound.append((alias.asname, "ergora"))
                continue
            if parts[1] not in (src_pkg, "_paths") and any(_is_private_symbol(part) for part in parts[1:]):
                viols.append((node.lineno, f"import {alias.name}"))
            if alias.asname:
                bound.append((alias.asname, alias.name if parts[1] not in (src_pkg, "_paths") else None))
        return bound, viols

    if node.level > 0:
        up = node.level - 1
        if up > len(cur_pkg_parts):
            return [(alias.asname or alias.name, None) for alias in node.names], viols
        base = cur_pkg_parts[: len(cur_pkg_parts) - up]
        full_parts = ["ergora", *base, *(node.module.split(".") if node.module else [])]
    elif node.module and (node.module == "ergora" or node.module.startswith("ergora.")):
        full_parts = node.module.split(".")
    else:
        return [(alias.asname or alias.name, None) for alias in node.names], viols

    target_pkg = full_parts[1] if len(full_parts) >= 2 else ""
    if target_pkg == "":
        for alias in node.names:
            local = alias.asname or alias.name
            if alias.name != "_paths" and _is_private_symbol(alias.name):
                viols.append((node.lineno, f"from ergora import {alias.name}"))
            cand = ["ergora", alias.name]
            is_cross_mod = alias.name not in (src_pkg, "_paths") and _is_ergora_module_path(cand, src_dir)
            bound.append((local, ".".join(cand) if is_cross_mod else None))
    elif target_pkg not in (src_pkg, "_paths"):
        if any(_is_private_symbol(part) for part in full_parts[1:]):
            viols.append((node.lineno, f"from {'.'.join(full_parts)} import ..."))
        for alias in node.names:
            local = alias.asname or alias.name
            if _is_private_symbol(alias.name):
                viols.append((node.lineno, f"from {'.'.join(full_parts)} import {alias.name}"))
            cand = [*full_parts, alias.name]
            bound.append((local, ".".join(cand) if _is_ergora_module_path(cand, src_dir) else None))
    else:
        for alias in node.names:
            bound.append((alias.asname or alias.name, None))
    return bound, viols


def _collect_walrus_targets(node: ast.AST, class_name: str | None) -> set[str]:
    """Collect PEP 572 ``:=`` targets inside a comprehension/lambda that bind in the owning lexical scope."""
    targets: set[str] = set()

    def _walk(sub: ast.AST) -> None:
        if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            return
        if isinstance(sub, ast.NamedExpr):
            targets.add(_mangle_name(sub.target.id, class_name))
        for child in ast.iter_child_nodes(sub):
            _walk(child)

    _walk(node)
    return targets


def _scan_scope_imports_and_shadows(
    stmts: list[ast.AST],
    *,
    initial_shadows: set[str],
    class_name: str | None,
    is_class_scope: bool,
    src_pkg: str,
    cur_pkg_parts: list[str],
    src_dir: Path,
) -> tuple[dict[str, set[str]], set[str], set[str], list[tuple[int, str]]]:
    """Collect direct cross-package module imports, shadowed locals, declared globals, and violations."""
    mod_imports: dict[str, set[str]] = {}
    local_shadows = set(initial_shadows)
    globals_declared: set[str] = set()
    nonlocals_declared: set[str] = set()
    class_ann_only: set[str] = set()
    viols: list[tuple[int, str]] = []

    def _m(name: str) -> str:
        return _mangle_name(name, class_name)

    def _scan(node: ast.AST) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            local_shadows.add(_m(node.name))
            for expr in (
                *node.decorator_list,
                *node.args.defaults,
                *(d for d in node.args.kw_defaults if d is not None),
                *(a.annotation for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs) if a.annotation is not None),
                *(a.annotation for a in (node.args.vararg, node.args.kwarg) if a is not None and a.annotation is not None),
                *([node.returns] if node.returns is not None else ()),
            ):
                _scan(expr)
            return
        if isinstance(node, ast.ClassDef):
            local_shadows.add(_m(node.name))
            for expr in (*node.bases, *(kw.value for kw in node.keywords), *node.decorator_list):
                _scan(expr)
            return
        if isinstance(node, ast.Lambda):
            for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                _scan(default)
            return
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            local_shadows.update(_collect_walrus_targets(node, class_name))
            return
        if isinstance(node, ast.Global):
            globals_declared.update(_m(name) for name in node.names)
            return
        if isinstance(node, ast.Nonlocal):
            nonlocals_declared.update(_m(name) for name in node.names)
            return
        if isinstance(node, ast.Import | ast.ImportFrom):
            bound, imp_viols = _import_bindings_and_violations(
                node, src_pkg=src_pkg, cur_pkg_parts=cur_pkg_parts, src_dir=src_dir,
            )
            viols.extend(imp_viols)
            for local_name, mod_path in bound:
                mangled = _m(local_name)
                if mod_path is not None:
                    mod_imports.setdefault(mangled, set()).add(mod_path)
                else:
                    local_shadows.add(mangled)
            return
        if isinstance(node, ast.AnnAssign) and node.value is None and is_class_scope:
            # In a class body, an annotation-only declaration leaves the class dict unset; an unbound read
            # uses LOAD_NAME and falls through to module globals, bypassing enclosing function locals.
            if isinstance(node.target, ast.Name):
                class_ann_only.add(_m(node.target.id))
            _scan(node.annotation)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            local_shadows.add(_m(node.id))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local_shadows.add(_m(node.name))
        elif isinstance(node, ast.NamedExpr):
            local_shadows.add(_m(node.target.id))
        elif isinstance(node, ast.MatchAs | ast.MatchStar) and node.name:
            local_shadows.add(_m(node.name))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            local_shadows.add(_m(node.rest))
        for child in ast.iter_child_nodes(node):
            _scan(child)

    for stmt in stmts:
        _scan(stmt)
    effective_globals = globals_declared | (class_ann_only - local_shadows - set(mod_imports) - nonlocals_declared)
    shadowed_only = (local_shadows - set(mod_imports)) - globals_declared - nonlocals_declared
    return mod_imports, shadowed_only, effective_globals, viols


def _find_cross_package_private_imports(
    tree: ast.AST,
    *,
    src_pkg: str,
    cur_pkg_parts: list[str],
    src_dir: Path = SRC_DIR,
) -> list[tuple[int, str]]:
    """Single-file syntactic import-binding boundary lint for cross-package private imports and attribute access.

    Scope (analogous to Ruff TID/SLF): blocks (1) cross-package ``import``/``from`` statements naming
    private modules or symbols (``_name``), and (2) private attribute access (``mod._priv``,
    ``ergora.pkg.mod._priv``) on names directly bound by cross-package ``import``/``from`` statements
    in the active lexical scope, while respecting inner-scope shadowing (parameters, comprehension
    targets, and inner local bindings) so ordinary object attributes (``obj._field``) stay allowed.

    Explicit non-goals (by design): cross-file module re-export aliasing or ``__init__.py`` /
    ``sys.modules`` side effects (package ``__init__.py`` files are already constrained to be
    side-effect-free by ``tests/test_architecture_boundaries.py``), variable aliasing
    (``alias = mod``), same-scope rebinding of an imported module identifier to a non-module object,
    flow-sensitive CFG analysis, container/heap tracking, dynamic ``getattr``/``importlib``, and
    interprocedural dataflow.
    """
    violations: list[tuple[int, str]] = []

    def _is_cross_pkg_mod(mod: str) -> bool:
        parts = mod.split(".")
        if len(parts) == 1:
            return parts[0] == "ergora"
        return parts[0] == "ergora" and parts[1] not in (src_pkg, "_paths")

    def _resolve_attr_chain(expr: ast.expr, env: dict[str, set[str]], class_name: str | None) -> set[str]:
        if isinstance(expr, ast.Name):
            return set(env.get(_mangle_name(expr.id, class_name), ()))
        if isinstance(expr, ast.Attribute):
            bases = _resolve_attr_chain(expr.value, env, class_name)
            resolved: set[str] = set()
            for prefix in bases:
                full = [*prefix.split("."), expr.attr]
                if _is_ergora_module_path(full, src_dir):
                    resolved.add(".".join(full))
            return resolved
        return set()

    def _clone_env(source: dict[str, set[str]]) -> dict[str, set[str]]:
        return {k: set(v) for k, v in source.items()}

    def _merge_envs(*envs: dict[str, set[str]]) -> dict[str, set[str]]:
        merged: dict[str, set[str]] = {}
        for item in envs:
            for k, v in item.items():
                if v:
                    merged.setdefault(k, set()).update(v)
        return merged

    def _pattern_bound_names(pattern: ast.pattern, cls_name: str) -> set[str]:
        names: set[str] = set()
        for sub in ast.walk(pattern):
            if isinstance(sub, ast.MatchAs | ast.MatchStar) and sub.name:
                names.add(_mangle_name(sub.name, cls_name))
            elif isinstance(sub, ast.MatchMapping) and sub.rest:
                names.add(_mangle_name(sub.rest, cls_name))
        return names

    def _walk_class_body(
        stmts: list[ast.stmt],
        start_env: dict[str, set[str]],
        cls_non_class: dict[str, set[str]],
        cls_name: str,
    ) -> dict[str, set[str]]:
        cur = _clone_env(start_env)
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                _walk_node(stmt.value, cur, non_class_env=cls_non_class, class_name=cls_name)
                for target in stmt.targets:
                    if not isinstance(target, ast.Name):
                        _walk_node(target, cur, non_class_env=cls_non_class, class_name=cls_name)
                    for bound_name in _target_names(target, cls_name):
                        cur.pop(bound_name, None)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    _walk_node(stmt.value, cur, non_class_env=cls_non_class, class_name=cls_name)
                    if isinstance(stmt.target, ast.Name):
                        cur.pop(_mangle_name(stmt.target.id, cls_name), None)
                    else:
                        _walk_node(stmt.target, cur, non_class_env=cls_non_class, class_name=cls_name)
                    _walk_node(stmt.annotation, cur, non_class_env=cls_non_class, class_name=cls_name)
                else:
                    _walk_node(stmt.annotation, cur, non_class_env=cls_non_class, class_name=cls_name)
                    if not isinstance(stmt.target, ast.Name):
                        _walk_node(stmt.target, cur, non_class_env=cls_non_class, class_name=cls_name)
            elif isinstance(stmt, ast.Import | ast.ImportFrom):
                stmt_bound, _ = _import_bindings_and_violations(
                    stmt, src_pkg=src_pkg, cur_pkg_parts=cur_pkg_parts, src_dir=src_dir,
                )
                for local_name, mod_path in stmt_bound:
                    mangled = _mangle_name(local_name, cls_name)
                    if mod_path is not None:
                        cur[mangled] = {mod_path}
                    else:
                        cur.pop(mangled, None)
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        mangled = _mangle_name(target.id, cls_name)
                        if mangled in mod_env:
                            cur[mangled] = set(mod_env[mangled])
                        else:
                            cur.pop(mangled, None)
                    else:
                        _walk_node(target, cur, non_class_env=cls_non_class, class_name=cls_name)
            elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                _walk_node(stmt, cur, non_class_env=cls_non_class, class_name=cls_name)
                cur.pop(_mangle_name(stmt.name, cls_name), None)
            elif isinstance(stmt, ast.If):
                _walk_node(stmt.test, cur, non_class_env=cls_non_class, class_name=cls_name)
                for wname in _collect_walrus_targets(stmt.test, cls_name):
                    cur.pop(wname, None)
                body_env = _walk_class_body(stmt.body, cur, cls_non_class, cls_name)
                else_env = _walk_class_body(stmt.orelse, cur, cls_non_class, cls_name) if stmt.orelse else cur
                cur = _merge_envs(body_env, else_env)
            elif isinstance(stmt, ast.With | ast.AsyncWith):
                for item in stmt.items:
                    _walk_node(item.context_expr, cur, non_class_env=cls_non_class, class_name=cls_name)
                    for wname in _collect_walrus_targets(item.context_expr, cls_name):
                        cur.pop(wname, None)
                    if item.optional_vars is not None:
                        if not isinstance(item.optional_vars, ast.Name):
                            _walk_node(item.optional_vars, cur, non_class_env=cls_non_class, class_name=cls_name)
                        for bound_name in _target_names(item.optional_vars, cls_name):
                            cur.pop(bound_name, None)
                cur = _walk_class_body(stmt.body, cur, cls_non_class, cls_name)
            elif isinstance(stmt, ast.For | ast.AsyncFor):
                _walk_node(stmt.iter, cur, non_class_env=cls_non_class, class_name=cls_name)
                for wname in _collect_walrus_targets(stmt.iter, cls_name):
                    cur.pop(wname, None)
                loop_start = _clone_env(cur)
                if not isinstance(stmt.target, ast.Name):
                    _walk_node(stmt.target, loop_start, non_class_env=cls_non_class, class_name=cls_name)
                for bound_name in _target_names(stmt.target, cls_name):
                    loop_start.pop(bound_name, None)
                loop_end = _walk_class_body(stmt.body, loop_start, cls_non_class, cls_name)
                after_loop = _merge_envs(cur, loop_end)
                cur = _walk_class_body(stmt.orelse, after_loop, cls_non_class, cls_name) if stmt.orelse else after_loop
            elif isinstance(stmt, ast.While):
                _walk_node(stmt.test, cur, non_class_env=cls_non_class, class_name=cls_name)
                for wname in _collect_walrus_targets(stmt.test, cls_name):
                    cur.pop(wname, None)
                loop_end = _walk_class_body(stmt.body, cur, cls_non_class, cls_name)
                after_loop = _merge_envs(cur, loop_end)
                cur = _walk_class_body(stmt.orelse, after_loop, cls_non_class, cls_name) if stmt.orelse else after_loop
            elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                body_end = _walk_class_body(stmt.body, cur, cls_non_class, cls_name)
                handler_base = _merge_envs(cur, body_end)
                else_end = _walk_class_body(stmt.orelse, body_end, cls_non_class, cls_name) if stmt.orelse else body_end
                outcomes: list[dict[str, set[str]]] = [else_end]
                for handler in stmt.handlers:
                    if handler.type is not None:
                        _walk_node(handler.type, handler_base, non_class_env=cls_non_class, class_name=cls_name)
                    h_start = _clone_env(handler_base)
                    if handler.name:
                        h_start.pop(_mangle_name(handler.name, cls_name), None)
                    outcomes.append(_walk_class_body(handler.body, h_start, cls_non_class, cls_name))
                merged = _merge_envs(*outcomes)
                cur = _walk_class_body(stmt.finalbody, merged, cls_non_class, cls_name) if stmt.finalbody else merged
            elif isinstance(stmt, ast.Match):
                _walk_node(stmt.subject, cur, non_class_env=cls_non_class, class_name=cls_name)
                for wname in _collect_walrus_targets(stmt.subject, cls_name):
                    cur.pop(wname, None)
                case_outcomes: list[dict[str, set[str]]] = [cur]
                for case in stmt.cases:
                    _walk_node(case.pattern, cur, non_class_env=cls_non_class, class_name=cls_name)
                    c_start = _clone_env(cur)
                    for bound_name in _pattern_bound_names(case.pattern, cls_name):
                        c_start.pop(bound_name, None)
                    if case.guard is not None:
                        _walk_node(case.guard, c_start, non_class_env=cls_non_class, class_name=cls_name)
                        for wname in _collect_walrus_targets(case.guard, cls_name):
                            c_start.pop(wname, None)
                    case_outcomes.append(_walk_class_body(case.body, c_start, cls_non_class, cls_name))
                cur = _merge_envs(*case_outcomes)
            else:
                _walk_node(stmt, cur, non_class_env=cls_non_class, class_name=cls_name)
                for wname in _collect_walrus_targets(stmt, cls_name):
                    cur.pop(wname, None)
        return cur

    def _derive_env(
        parent_env: dict[str, set[str]],
        mod_imports: dict[str, set[str]],
        shadows: set[str],
        *,
        globals_declared: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, set[str]]:
        env = {k: set(v) for k, v in parent_env.items() if k not in shadows}
        for name in globals_declared:
            if name in mod_env:
                env[name] = set(mod_env[name])
            else:
                env.pop(name, None)
        for name, mods in mod_imports.items():
            env[name] = set(mods)
        return env

    def _walk_node(
        node: ast.AST,
        env: dict[str, set[str]],
        *,
        non_class_env: dict[str, set[str]],
        class_name: str | None,
    ) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            type_params = tuple(getattr(node, "type_params", ()))
            tp_names = {_mangle_name(tp.name, class_name) for tp in type_params if hasattr(tp, "name")}
            tp_bound_env = _derive_env(env, {}, tp_names)
            tp_non_class_env = _derive_env(non_class_env, {}, tp_names)
            for expr in (
                *node.decorator_list,
                *node.args.defaults,
                *(d for d in node.args.kw_defaults if d is not None),
            ):
                _walk_node(expr, env, non_class_env=non_class_env, class_name=class_name)
            for tp in type_params:
                _walk_node(tp, tp_bound_env, non_class_env=tp_non_class_env, class_name=class_name)
            ann_env = tp_bound_env if tp_names else env
            for expr in (
                *(a.annotation for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs) if a.annotation is not None),
                *(a.annotation for a in (node.args.vararg, node.args.kwarg) if a is not None and a.annotation is not None),
                *([node.returns] if node.returns is not None else ()),
            ):
                _walk_node(
                    expr,
                    ann_env,
                    non_class_env=tp_non_class_env if tp_names else non_class_env,
                    class_name=class_name,
                )
            mods, shadows, globals_decl, viols = _scan_scope_imports_and_shadows(
                list(node.body),
                initial_shadows=_function_param_names(node.args, class_name) | tp_names,
                class_name=class_name,
                is_class_scope=False,
                src_pkg=src_pkg,
                cur_pkg_parts=cur_pkg_parts,
                src_dir=src_dir,
            )
            violations.extend(viols)
            fn_env = _derive_env(non_class_env, mods, shadows, globals_declared=globals_decl)
            for stmt in node.body:
                _walk_node(stmt, fn_env, non_class_env=fn_env, class_name=class_name)
            return
        if isinstance(node, ast.ClassDef):
            type_params = tuple(getattr(node, "type_params", ()))
            tp_names = {_mangle_name(tp.name, class_name) for tp in type_params if hasattr(tp, "name")}
            tp_bound_env = _derive_env(env, {}, tp_names)
            tp_non_class_env = _derive_env(non_class_env, {}, tp_names)
            for expr in node.decorator_list:
                _walk_node(expr, env, non_class_env=non_class_env, class_name=class_name)
            for tp in type_params:
                _walk_node(tp, tp_bound_env, non_class_env=tp_non_class_env, class_name=class_name)
            header_env = tp_bound_env if tp_names else env
            for expr in (*node.bases, *(kw.value for kw in node.keywords)):
                _walk_node(
                    expr,
                    header_env,
                    non_class_env=tp_non_class_env if tp_names else non_class_env,
                    class_name=class_name,
                )
            mods, shadows, globals_decl, viols = _scan_scope_imports_and_shadows(
                list(node.body),
                initial_shadows=set(),
                class_name=node.name,
                is_class_scope=True,
                src_pkg=src_pkg,
                cur_pkg_parts=cur_pkg_parts,
                src_dir=src_dir,
            )
            violations.extend(viols)
            # Class bodies execute sequentially with LOAD_NAME: unbound class-body names fall back to mod_env
            # until their binding statement runs, while methods/nested classes skip the class namespace entirely.
            cls_non_class = tp_non_class_env if tp_names else non_class_env
            cur_cls_env = _derive_env(cls_non_class, {}, set(), globals_declared=globals_decl | shadows | set(mods))
            _walk_class_body(node.body, cur_cls_env, cls_non_class, node.name)
            return
        if isinstance(node, ast.Lambda):
            for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                _walk_node(default, env, non_class_env=non_class_env, class_name=class_name)
            lam_shadows = _function_param_names(node.args, class_name) | _collect_walrus_targets(node.body, class_name)
            lam_env = _derive_env(non_class_env, {}, lam_shadows)
            _walk_node(node.body, lam_env, non_class_env=lam_env, class_name=class_name)
            return
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            comp_shadows: set[str] = set()
            for gen in node.generators:
                comp_shadows.update(_target_names(gen.target, class_name))
            comp_env = _derive_env(non_class_env, {}, comp_shadows)
            for idx, gen in enumerate(node.generators):
                iter_env = env if idx == 0 else comp_env
                _walk_node(
                    gen.iter,
                    iter_env,
                    non_class_env=non_class_env if idx == 0 else comp_env,
                    class_name=class_name,
                )
                _walk_node(gen.target, comp_env, non_class_env=comp_env, class_name=class_name)
                for cond in gen.ifs:
                    _walk_node(cond, comp_env, non_class_env=comp_env, class_name=class_name)
            elts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
            for elt in elts:
                _walk_node(elt, comp_env, non_class_env=comp_env, class_name=class_name)
            return
        if isinstance(node, ast.Attribute) and _is_private_symbol(node.attr):
            bases = _resolve_attr_chain(node.value, env, class_name)
            blocked = sorted(
                mod for mod in bases if _is_cross_pkg_mod(mod) and not (mod == "ergora" and node.attr == "_paths")
            )
            if blocked:
                violations.append((node.lineno, f"{blocked[0]}.{node.attr}"))
        for child in ast.iter_child_nodes(node):
            _walk_node(child, env, non_class_env=non_class_env, class_name=class_name)

    top_stmts: list[ast.AST] = list(tree.body) if isinstance(tree, ast.Module) else [tree]
    mod_env: dict[str, set[str]] = {}
    top_mods, top_shadows, _top_globals, top_viols = _scan_scope_imports_and_shadows(
        top_stmts,
        initial_shadows=set(),
        class_name=None,
        is_class_scope=False,
        src_pkg=src_pkg,
        cur_pkg_parts=cur_pkg_parts,
        src_dir=src_dir,
    )
    violations.extend(top_viols)
    mod_env = _derive_env({}, top_mods, top_shadows)
    for stmt in top_stmts:
        _walk_node(stmt, mod_env, non_class_env=mod_env, class_name=None)
    return list(dict.fromkeys(violations))


def test_zero_cross_package_private_imports():
    # Self-checks: allowed exceptions (including ordinary obj._field and inner-scope shadowing)
    # vs blocked cross-package private imports and imported-module private attribute accesses.
    allowed_cases = (
        ("agents", ["agents"], "from ergora._paths import IMPORT_ROOT\n"),
        ("autopilot", ["autopilot"], "from ergora.autopilot._store import AutopilotStore\n"),
        ("autopilot", ["autopilot"], "from ergora.autopilot import _store\nx = _store._private\n"),
        ("campaigns", ["campaigns"], "from ergora.agents.runs import __all__\n"),
        ("autopilot", ["autopilot"], "def f(obj):\n    return obj._field\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\ndef f(mcp):\n    return mcp._field\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\nvals = [mcp._field for mcp in views]\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\nfn = lambda mcp: mcp._field\n"),
        ("autopilot", ["autopilot"], "import ergora.agents.mcp\nfn = lambda ergora: ergora.agents.mcp._field\n"),
        ("autopilot", ["autopilot"], "from ergora.agents.mcp import ResourceView\nv = ResourceView({})\nx = v._field\n"),
        (
            "autopilot",
            ["autopilot"],
            "def helper():\n    from ergora.definitions import workflows as v\n    return v\nv = ResourceView({})\nx = v._field\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.definitions import workflows as v\ndef helper():\n    v = ResourceView({})\n    return v._field\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp as peer\nclass Hooks:\n    peer = record\n    field = peer._field\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\ndef f(rows):\n    return [mcp._field for row in rows if (mcp := row) is not None]\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "mcp = object()\ndef outer():\n    from ergora.agents import mcp\n    def inner():\n        global mcp\n        return mcp._field\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\ndef outer(row):\n    def inner(value=(mcp := row)):\n        return value\n    return mcp._field\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\nclass Limits:\n    mcp: mcp._kind = record\n",
        ),
    )
    for src_pkg, pkg_parts, snippet in allowed_cases:
        assert not _find_cross_package_private_imports(
            ast.parse(snippet), src_pkg=src_pkg, cur_pkg_parts=pkg_parts
        ), (src_pkg, snippet)

    blocked_cases = (
        ("campaigns", ["campaigns", "application_impl"], "from ergora.agents.runs import _continuation_run_id\n"),
        ("development", ["development"], "from ..configuration.verification import _fields\n"),
        ("campaigns", ["campaigns"], "from ergora.autopilot._store import AutopilotStore\n"),
        ("campaigns", ["campaigns"], "import ergora.autopilot._store\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp as task_mcp\nx = task_mcp._REPO_BYTES\n"),
        ("autopilot", ["autopilot"], "import ergora.agents.mcp as task_mcp\nx = task_mcp._scope_resources\n"),
        ("autopilot", ["autopilot"], "import ergora.definitions.workflows\nx = ergora.definitions.workflows._within\n"),
        ("autopilot", ["autopilot"], "import ergora.agents.mcp\nimport ergora as pkg\nx = pkg.agents.mcp._SCAN_BYTES\n"),
        ("agents", ["agents"], "from ..definitions import workflows\nworkflows._within()\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\ndef f(limit=mcp._SCAN_BYTES):\n    return limit\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\nmcp._SCAN_BYTES = 1\n"),
        ("autopilot", ["autopilot"], "from ergora import agents as a\nx = a.mcp._SCAN_BYTES\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\npublish(limit=mcp._SCAN_BYTES)\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\npublish(**mcp._kwargs)\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\nmatch x:\n    case mcp._SCAN_BYTES:\n        pass\n"),
        ("autopilot", ["autopilot"], "from ergora.agents import mcp\n[None for mcp._SCAN_BYTES in (1,)]\n"),
        ("autopilot", ["autopilot"], "class C:\n    from ergora.agents import mcp as __peer\n    limit = _C__peer._SCAN_BYTES\n"),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.definitions import workflows as peer\nclass Hooks:\n    peer = None\n    callbacks = [peer._within for _ in (0,)]\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "def reader():\n    return peer._SCAN_BYTES\nfrom ergora.agents import mcp as peer\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp as peer\nclass Outer:\n    peer = None\n    class Inner:\n        limit = peer._SCAN_BYTES\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\ndef outer(mcp):\n    def read():\n        global mcp\n        return mcp._SCAN_BYTES\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\ndef outer(mcp):\n    def inner():\n        global mcp\n        def leaf():\n            return mcp._SCAN_BYTES\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\nclass Limits:\n    mcp: object\n    size = mcp._SCAN_BYTES\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\ndef factory(mcp):\n    class Limits:\n        mcp: object\n        size = mcp._SCAN_BYTES\n    return Limits\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\nclass Limits:\n    mcp = mcp._SCAN_BYTES\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "class Limits:\n    if enabled:\n        from ergora.agents import mcp\n        size = mcp._SCAN_BYTES\n",
        ),
        (
            "autopilot",
            ["autopilot"],
            "from ergora.agents import mcp\nclass Limits:\n    mcp = object()\n    del mcp\n    size = mcp._SCAN_BYTES\n",
        ),
    )
    if sys.version_info >= (3, 12):
        blocked_cases = (
            *blocked_cases,
            (
                "autopilot",
                ["autopilot"],
                "from ergora.agents import mcp\ndef read[T: mcp._SnapshotResource](value: T) -> T:\n    return value\n",
            ),
            (
                "autopilot",
                ["autopilot"],
                "class Registry:\n    from ergora.agents import mcp\n    def read[T: mcp._SnapshotResource](self, value: T) -> T:\n        return value\n",
            ),
            (
                "autopilot",
                ["autopilot"],
                "from ergora.agents import mcp\nclass Box[T: mcp._SnapshotResource]:\n    pass\n",
            ),
        )
    for src_pkg, pkg_parts, snippet in blocked_cases:
        assert _find_cross_package_private_imports(
            ast.parse(snippet), src_pkg=src_pkg, cur_pkg_parts=pkg_parts
        ), (src_pkg, snippet)

    violations: list[str] = []
    for path in sorted(SRC_DIR.rglob("*.py")):
        rel = path.relative_to(SRC_DIR)
        if rel.parts[0] == "data":
            continue
        src_pkg = rel.parts[0] if len(rel.parts) >= 2 else ""
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, detail in _find_cross_package_private_imports(
            tree, src_pkg=src_pkg, cur_pkg_parts=list(rel.parts[:-1]),
        ):
            violations.append(f"{rel.as_posix()}:{lineno}: {detail}")
    assert not violations, f"Cross-package private import/boundary access forbidden: {violations}"


def test_generated_code_map_is_up_to_date() -> None:
    """AST-generated architecture CODE_MAP.md (EN + zh-CN) must match current src/ergora."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "dev" / "gen_code_map.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        "Auto-generated CODE_MAP.md is out of date; run `python3 scripts/dev/gen_code_map.py`.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
