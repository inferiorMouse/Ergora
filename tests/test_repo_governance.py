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

# Top-level packages must form a directed acyclic graph.
ALLOWED_LEGACY_PACKAGE_CYCLE_EDGES = frozenset()
ALLOWED_LEGACY_SCC_PACKAGES = frozenset()

CLEAN_COMPLEXITY_TARGETS = (
    "src/ergora/__init__.py",
    "src/ergora/__main__.py",
    "src/ergora/identity.py",
    "src/ergora/_paths.py",
    "src/ergora/agents/__init__.py",
    "src/ergora/agents/backend_adapters/__init__.py",
    "src/ergora/agents/backend_adapters/antigravity.py",
    "src/ergora/agents/backend_adapters/base.py",
    "src/ergora/agents/backend_adapters/claude.py",
    "src/ergora/agents/backend_adapters/command.py",
    "src/ergora/agents/backend_adapters/headless.py",
    "src/ergora/agents/backend_adapters/miniswe.py",
    "src/ergora/agents/backends.py",
    "src/ergora/agents/mcp.py",
    "src/ergora/agents/workflow_tools.py",
    "src/ergora/agents/flow_map.py",
    "src/ergora/autopilot/__init__.py",
    "src/ergora/autopilot/_checkpoints.py",
    "src/ergora/autopilot/_dispatch.py",
    "src/ergora/autopilot/_events.py",
    "src/ergora/autopilot/_evidence.py",
    "src/ergora/autopilot/_owner_receipts.py",
    "src/ergora/autopilot/_scheduler.py",
    "src/ergora/autopilot/_store.py",
    "src/ergora/autopilot/_types.py",
    "src/ergora/autopilot/engine.py",
    "src/ergora/autopilot/handoff.py",
    "src/ergora/autopilot/profiles.py",
    "src/ergora/autopilot/specialist_selection.py",
    "src/ergora/autopilot/supervisor.py",
    "src/ergora/configuration/__init__.py",
    "src/ergora/configuration/bindings.py",
    "src/ergora/configuration/catalog.py",
    "src/ergora/configuration/document_yaml.py",
    "src/ergora/configuration/projects.py",
    "src/ergora/configuration/validation.py",
    "src/ergora/definitions/__init__.py",
    "src/ergora/definitions/graph_contracts.py",
    "src/ergora/definitions/packages.py",
    "src/ergora/development/__init__.py",
    "src/ergora/development/review/__init__.py",
    "src/ergora/development/review/hotspot_tool.py",
    "src/ergora/development/review/hotspots.py",
    "src/ergora/evidence/agent_sources.py",
    "src/ergora/execution/process_monitor.py",
    "src/ergora/graph/kernel.py",
    "src/ergora/graph/loop.py",
    "src/ergora/graph/receipt_fields.py",
    "src/ergora/graph/signed_notice.py",
    "src/ergora/graph/task_acceptance.py",
    "src/ergora/improvement/__init__.py",
    "src/ergora/improvement/case_markdown.py",
    "src/ergora/improvement/evaluation.py",
    "src/ergora/improvement/retrospectives.py",
    "src/ergora/improvement/rsi_policy.py",
    "src/ergora/improvement/shared_cases.py",
    "src/ergora/interfaces/__init__.py",
    "src/ergora/interfaces/autopilot_cli.py",
    "src/ergora/interfaces/autopilot_http.py",
    "src/ergora/interfaces/cli.py",
    "src/ergora/issues/__init__.py",
    "src/ergora/issues/backends.py",
    "src/ergora/issues/identity.py",
    "src/ergora/issues/snapshots.py",
    "src/ergora/operations/__init__.py",
    "src/ergora/runtime/__init__.py",
    "src/ergora/runtime/budget_clock.py",
    "src/ergora/runtime/fixed_checks.py",
    "src/ergora/runtime/windows_job.py",
    "src/ergora/storage/__init__.py",
    "src/ergora/agents/artifact_query.py",
    "src/ergora/storage/artifact_query.py",
    "src/ergora/storage/artifacts.py",
    "src/ergora/storage/urls.py",
)

# Core & domain first-party modules verified at 0 errors under Pyright `standard` mode
# (zero-optional-dependency; safe in both lightweight CI and developer venvs).
# Optional-extra modules (`interfaces/autopilot_http.py` -> fastapi/pydantic;
# `graph/durable_temporal.py` -> temporalio)
# stay outside zero-optional-dependency Pyright targets.
PYRIGHT_STANDARD_TARGETS = (
    "src/ergora/__init__.py",
    "src/ergora/__main__.py",
    "src/ergora/identity.py",
    "src/ergora/_paths.py",
    "src/ergora/agents/__init__.py",
    "src/ergora/agents/active_fixed_check.py",
    "src/ergora/agents/backend_adapters/__init__.py",
    "src/ergora/agents/backend_adapters/antigravity.py",
    "src/ergora/agents/backend_adapters/base.py",
    "src/ergora/agents/backend_adapters/claude.py",
    "src/ergora/agents/backend_adapters/codex.py",
    "src/ergora/agents/backend_adapters/command.py",
    "src/ergora/agents/backend_adapters/deepseek.py",
    "src/ergora/agents/backend_adapters/headless.py",
    "src/ergora/agents/backend_adapters/miniswe.py",
    "src/ergora/agents/backends.py",
    "src/ergora/agents/graphs.py",
    "src/ergora/agents/invocation.py",
    "src/ergora/agents/job_tool.py",
    "src/ergora/agents/packaging_consultation.py",
    "src/ergora/agents/recipient_gate.py",
    "src/ergora/agents/review_requests.py",
    "src/ergora/agents/runs.py",
    "src/ergora/agents/workflow_tools.py",
    "src/ergora/agents/flow_map.py",
    "src/ergora/autopilot/__init__.py",
    "src/ergora/autopilot/_checkpoints.py",
    "src/ergora/autopilot/_dispatch.py",
    "src/ergora/autopilot/_events.py",
    "src/ergora/autopilot/_evidence.py",
    "src/ergora/autopilot/_owner_receipts.py",
    "src/ergora/autopilot/_scheduler.py",
    "src/ergora/autopilot/_store.py",
    "src/ergora/autopilot/_types.py",
    "src/ergora/autopilot/engine.py",
    "src/ergora/autopilot/handoff.py",
    "src/ergora/autopilot/profiles.py",
    "src/ergora/autopilot/specialist_selection.py",
    "src/ergora/autopilot/supervisor.py",
    "src/ergora/autopilot/tool_nodes.py",
    "src/ergora/configuration/__init__.py",
    "src/ergora/configuration/bindings.py",
    "src/ergora/configuration/catalog.py",
    "src/ergora/configuration/document_yaml.py",
    "src/ergora/configuration/projects.py",
    "src/ergora/configuration/validation.py",
    "src/ergora/configuration/verification.py",
    "src/ergora/definitions/__init__.py",
    "src/ergora/definitions/agents.py",
    "src/ergora/definitions/bundles.py",
    "src/ergora/definitions/graph_contracts.py",
    "src/ergora/definitions/packages.py",
    "src/ergora/definitions/skills.py",
    "src/ergora/definitions/workflows.py",
    "src/ergora/development/__init__.py",
    "src/ergora/development/dags.py",
    "src/ergora/development/review/__init__.py",
    "src/ergora/development/review/hotspot_tool.py",
    "src/ergora/development/review/hotspots.py",
    "src/ergora/development/review/packets.py",
    "src/ergora/development/review/sources.py",
    "src/ergora/evidence/agent_sources.py",
    "src/ergora/evidence/mcp_cleanup.py",
    "src/ergora/execution/process_monitor.py",
    "src/ergora/graph/acceptance_projection.py",
    "src/ergora/graph/decision_receipts.py",
    "src/ergora/graph/frozen_plan.py",
    "src/ergora/graph/kernel.py",
    "src/ergora/graph/loop.py",
    "src/ergora/graph/receipt_fields.py",
    "src/ergora/graph/receipts.py",
    "src/ergora/graph/signed_notice.py",
    "src/ergora/graph/task_acceptance.py",
    "src/ergora/graph/wake_evidence.py",
    "src/ergora/improvement/__init__.py",
    "src/ergora/improvement/case_markdown.py",
    "src/ergora/improvement/document_corrections.py",
    "src/ergora/improvement/evaluation.py",
    "src/ergora/improvement/kernel.py",
    "src/ergora/improvement/memory.py",
    "src/ergora/improvement/research.py",
    "src/ergora/improvement/retrospectives.py",
    "src/ergora/improvement/shared_cases.py",
    "src/ergora/improvement/skill_adoption.py",
    "src/ergora/interfaces/__init__.py",
    "src/ergora/interfaces/autopilot_cli.py",
    "src/ergora/interfaces/cli.py",
    "src/ergora/interfaces/composition_preview.py",
    "src/ergora/issues/__init__.py",
    "src/ergora/issues/application.py",
    "src/ergora/issues/backends.py",
    "src/ergora/issues/identity.py",
    "src/ergora/issues/snapshots.py",
    "src/ergora/issues/writebacks.py",
    "src/ergora/operations/__init__.py",
    "src/ergora/operations/backups.py",
    "src/ergora/operations/services.py",
    "src/ergora/operations/tools.py",
    "src/ergora/runtime/__init__.py",
    "src/ergora/runtime/action_observations.py",
    "src/ergora/runtime/budget_clock.py",
    "src/ergora/runtime/fixed_checks.py",
    "src/ergora/runtime/gpu_pool.py",
    "src/ergora/runtime/processes.py",
    "src/ergora/runtime/windows_job.py",
    "src/ergora/storage/__init__.py",
    "src/ergora/storage/assets.py",
    "src/ergora/storage/git.py",
    "src/ergora/storage/state.py",
    "src/ergora/storage/urls.py",
)

# Additional targets checked in basic mode by lightweight CI.
PYRIGHT_CLEAN_TARGETS = (
    *PYRIGHT_STANDARD_TARGETS,
    "src/ergora/configuration/registrations.py",
    "src/ergora/runtime/gpu_guard.py",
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


def _find_tool(name: str) -> str | None:
    return shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).resolve().parent))


def _is_test_module_name(name: str) -> bool:
    return name.startswith(("test_", "tests.test_"))


def _count_cross_test_imports(path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module and _is_test_module_name(node.module):
                count += 1
            elif node.level > 0 and not node.module:
                count += sum(1 for alias in node.names if alias.name.startswith("test_"))
        elif isinstance(node, ast.Import):
            count += sum(1 for alias in node.names if _is_test_module_name(alias.name))
    return count


def _ruff_violations(ruff_bin: str, *args: str) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [ruff_bin, "check", "--output-format", "json", *args],
        cwd=ROOT,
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
    assert "--strict-markers" in pytest_cfg["addopts"]

    ruff = pyproject["tool"]["ruff"]
    assert "src/ergora/data" in ruff["extend-exclude"]
    assert ruff["force-exclude"] is True
    selected = set(ruff["lint"]["select"])
    assert {"E", "F", "B", "I", "UP", "SIM", "RUF", "S602", "PLR1714", "PLR5501"}.issubset(selected)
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


def test_cross_test_import_ratchet_does_not_increase():
    per_file: dict[str, int] = {}
    for path in sorted(TESTS_DIR.rglob("*.py")):
        count = _count_cross_test_imports(path)
        if count:
            per_file[path.relative_to(TESTS_DIR).as_posix()] = count
    total = sum(per_file.values())
    assert total <= CROSS_TEST_IMPORT_RATCHET, (
        f"Cross-test `from test_* import` count grew to {total} (ratchet={CROSS_TEST_IMPORT_RATCHET}); "
        "move shared fixtures into tests/conftest.py instead."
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


def test_whole_repo_ruff_ratchet_and_clean_targets():
    ruff_bin = _find_tool("ruff")
    assert ruff_bin is not None, "ruff binary must be installed to enforce whole-repo static gates"

    repo_violations = _ruff_violations(ruff_bin, "src/ergora", "tests", "examples")
    assert not repo_violations, (
        "Whole-repo Ruff deep rules must stay at 0 violations: "
        + ", ".join(f"{v['filename']}:{v['location']['row']} {v['code']}" for v in repo_violations[:10])
    )

    complexity_violations = _ruff_violations(
        ruff_bin,
        "--extend-select",
        "C901,PLR0911,PLR0912,PLR0913,PLR0915",
        *CLEAN_COMPLEXITY_TARGETS,
    )
    assert not complexity_violations, (
        "Clean complexity targets must stay free of C901/PLR0911/PLR0912/PLR0913/PLR0915 violations: "
        + ", ".join(f"{v['filename']}:{v['location']['row']} {v['code']}" for v in complexity_violations[:10])
    )


def test_pyright_clean_targets_when_installed():
    pyright_bin = _find_tool("pyright")
    if pyright_bin is None:
        return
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


def test_pyright_standard_targets_when_installed():
    pyright_bin = _find_tool("pyright")
    if pyright_bin is None:
        return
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
        'id="char-widget"',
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


def _find_cross_package_private_imports(
    tree: ast.AST,
    *,
    src_pkg: str,
    cur_pkg_parts: list[str],
) -> list[tuple[int, str]]:
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "ergora" and len(parts) >= 2:
                    target_pkg = parts[1]
                    if target_pkg not in (src_pkg, "_paths") and any(_is_private_symbol(p) for p in parts[1:]):
                        violations.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                if up > len(cur_pkg_parts):
                    continue
                base = cur_pkg_parts[: len(cur_pkg_parts) - up]
                full_parts = ["ergora", *base, *(node.module.split(".") if node.module else [])]
            elif node.module and (node.module == "ergora" or node.module.startswith("ergora.")):
                full_parts = node.module.split(".")
            else:
                continue
            target_pkg = full_parts[1] if len(full_parts) >= 2 else ""
            if target_pkg == "":
                for alias in node.names:
                    if alias.name != "_paths" and _is_private_symbol(alias.name):
                        violations.append((node.lineno, f"from ergora import {alias.name}"))
            elif target_pkg not in (src_pkg, "_paths"):
                if any(_is_private_symbol(p) for p in full_parts[1:]):
                    violations.append((node.lineno, f"from {'.'.join(full_parts)} import ..."))
                for alias in node.names:
                    if _is_private_symbol(alias.name):
                        violations.append((node.lineno, f"from {'.'.join(full_parts)} import {alias.name}"))
    return violations


def test_zero_cross_package_private_imports():
    # Self-checks: allowed exceptions vs blocked cross-package private imports.
    allowed_cases = (
        ("agents", ["agents"], "from ergora._paths import IMPORT_ROOT\n"),
        ("autopilot", ["autopilot"], "from ergora.autopilot._store import AutopilotStore\n"),
        ("campaigns", ["campaigns"], "from ergora.agents.runs import __all__\n"),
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
            tree, src_pkg=src_pkg, cur_pkg_parts=list(rel.parts[:-1])
        ):
            violations.append(f"{rel.as_posix()}:{lineno}: {detail}")
    assert not violations, f"Cross-package private import(s) forbidden: {violations}"
