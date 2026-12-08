"""Static import contracts for the installed, first-party control plane."""

import ast
import sys
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest

import ergora


@pytest.fixture(scope="module")
def module_paths():
    root = Path(ergora.__file__).parent
    modules = {}
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if relative.parts[0] == "data":
            continue
        parts = relative.with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules[".".join(("ergora", *parts))] = path
    return modules


@pytest.fixture(scope="module")
def module_imports(module_paths):
    imports = {}
    for module, path in module_paths.items():
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        names = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                source = resolve_name("." * node.level + (node.module or ""), package)
                names.add(source)
                names.update(f"{source}.{alias.name}" for alias in node.names)
        imports[module] = names
    return imports


@pytest.fixture(scope="module")
def local_dependencies(module_imports):
    return {
        module: names & module_imports.keys()
        for module, names in module_imports.items()
    }


def test_responsibility_packages_have_no_initialization_side_effects(module_paths):
    for module, path in module_paths.items():
        if module != "ergora" and path.name == "__init__.py":
            body = ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body
            if module != "ergora.runtime.jobs":
                assert not body, module
                continue
            *imports, exports = body
            imported_names = set()
            for node in imports:
                assert isinstance(node, ast.ImportFrom)
                assert resolve_name("." * node.level + (node.module or ""), module) in {
                    "ergora.runtime.jobs.contract", "ergora.runtime.jobs.registry",
                }
                assert all(alias.name != "*" and alias.asname is None for alias in node.names)
                imported_names.update(alias.name for alias in node.names)
            assert isinstance(exports, ast.Assign) and len(exports.targets) == 1
            assert isinstance(exports.targets[0], ast.Name) and exports.targets[0].id == "__all__"
            assert isinstance(exports.value, ast.List | ast.Tuple)
            assert all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in exports.value.elts)
            assert set(ast.literal_eval(exports.value)) == imported_names


def test_control_plane_import_graph_is_acyclic(local_dependencies):
    tuple(TopologicalSorter(local_dependencies).static_order())


@pytest.mark.parametrize("module,allowed", [
    ("ergora._paths", set()),
    ("ergora.configuration.catalog", {"ergora._paths"}),
    ("ergora.configuration.validation", {"ergora._paths"}),
    ("ergora.storage.state", set()), ("ergora.storage.git", set()),
    ("ergora.runtime.github_actions_notice", set()),
    ("ergora.storage.assets", {"ergora.identity"}),
    ("ergora.improvement.case_markdown", {"ergora.storage.assets"}),
    ("ergora.definitions.graph_contracts", set()),
    ("ergora.development.dags", {"ergora.definitions.graph_contracts"}), ("ergora.issues.identity", {"ergora.storage.urls"}),
    ("ergora.runtime.action_observations", set()),
    ("ergora.runtime.budget_clock", set()),
    ("ergora.evidence.handoff", {
        "ergora._paths", "ergora.configuration", "ergora.configuration.validation",
        "ergora.storage.assets", "ergora.storage.candidate_exports", "ergora.issues.identity",
    }),
    ("ergora.runtime.windows_job", set()),
    ("ergora.runtime.processes", {"ergora.runtime.windows_job"}),
    ("ergora.configuration.verification", {"ergora.storage.assets"}),
    ("ergora.execution.verification", {
        "ergora.configuration.verification", "ergora.storage.assets", "ergora.storage.git",
    }),
])
def test_foundations_do_not_depend_on_application_modules(local_dependencies, module_imports, module, allowed):
    assert local_dependencies[module] <= allowed, (module, local_dependencies[module] - allowed)
    if module in {
        "ergora.runtime.github_actions_notice",
        "ergora._paths", "ergora.configuration.catalog", "ergora.definitions.graph_contracts", "ergora.development.dags",
        "ergora.issues.identity",
        "ergora.runtime.action_observations", "ergora.runtime.budget_clock",
        "ergora.storage.git",
        "ergora.execution.verification", "ergora.improvement.case_markdown", "ergora.storage.assets",
    }:
        external_roots = {name.split(".")[0] for name in module_imports[module]
                          if name.split(".")[0] != "ergora"}
        assert external_roots <= sys.stdlib_module_names


def test_job_runner_foundation_imports_only_stdlib_and_runtime(module_imports):
    for module, imports in module_imports.items():
        if module.startswith("ergora.runtime.jobs."):
            assert all(name.split(".")[0] in sys.stdlib_module_names
                       or name == "ergora.runtime" or name.startswith("ergora.runtime.") for name in imports), module


def test_configuration_verification_uses_only_stdlib(module_imports):
    external_roots = {name.split(".")[0] for name in module_imports["ergora.configuration.verification"]
                      if name.split(".")[0] != "ergora"}
    assert external_roots <= sys.stdlib_module_names


def test_application_modules_do_not_import_entry_points(local_dependencies):
    entry_points = {
        module
        for module in local_dependencies
        if module in {"ergora.__main__", "ergora.interfaces"}
        or module.startswith("ergora.interfaces.")
    }
    for module, dependencies in local_dependencies.items():
        if module not in entry_points:
            assert not dependencies & entry_points, (module, dependencies & entry_points)


def test_reference_internals_are_imported_only_at_the_boundary(module_imports):
    internal_roots = ("agent_platform", "dev_platform", "perf_temporal", "ergora.data.reference")
    for module, names in module_imports.items():
        internals = {name for name in names if any(name == root or name.startswith(root + ".") for root in internal_roots)}
        assert not internals, (module, internals)



_AUTHORITATIVE_WRITE_GATES: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    (
        "ergora.configuration.registration_files",
        frozenset({"registration_io"}),
        frozenset({"ergora.configuration.registrations"}),
    ),
    (
        "ergora.agents.check_operations",
        frozenset({"authorize_candidate_check", "stop_candidate_check"}),
        frozenset({"ergora.interfaces.cli"}),
    ),
    (
        "ergora.issues.backends",
        frozenset({"create_comment", "add_label"}),
        frozenset({"ergora.issues.backends", "ergora.issues.writebacks"}),
    ),
    (
        "ergora.issues.writebacks",
        frozenset({"send"}),
        frozenset({"ergora.issues.writebacks", "ergora.interfaces.cli", "ergora.interfaces.web"}),
    ),
    (
        "ergora.operations.backups",
        frozenset({"create", "restore"}),
        frozenset({"ergora.operations.backups", "ergora.interfaces.cli"}),
    ),
    (
        "ergora.operations.services",
        frozenset({"control"}),
        frozenset({"ergora.operations.services", "ergora.interfaces.cli", "ergora.interfaces.web"}),
    ),
)


def _imports_target_module(tree: ast.AST, package: str, target_module: str) -> bool:
    parent_pkg, _, leaf = target_module.rpartition(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == target_module or alias.name.startswith(target_module + ".") for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            source = resolve_name("." * node.level + (node.module or ""), package)
            if source == target_module:
                return True
            if source == parent_pkg and any(alias.name in (leaf, "*") for alias in node.names):
                return True
        elif isinstance(node, ast.Call) and _is_dynamic_import_of(node, target_module):
            return True
    return False


def _is_dynamic_import_of(node: ast.Call, target_module: str) -> bool:
    func = node.func
    is_import_call = (
        (isinstance(func, ast.Attribute) and func.attr == "import_module")
        or (isinstance(func, ast.Name) and func.id in {"import_module", "__import__"})
    )
    if not is_import_call or not node.args:
        return False
    first = node.args[0]
    return isinstance(first, ast.Constant) and first.value == target_module


def _find_guarded_symbol_uses(
    tree: ast.AST,
    *,
    package: str,
    target_module: str,
    guarded_symbols: frozenset[str],
) -> list[tuple[int, str]]:
    """Return (lineno, reason) for direct, relative, aliased, wildcard, or getattr references to guarded symbols."""
    findings: list[tuple[int, str]] = []
    imports_target = _imports_target_module(tree, package, target_module)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = resolve_name("." * node.level + (node.module or ""), package)
            if source == target_module:
                for alias in node.names:
                    if alias.name == "*":
                        findings.append((node.lineno, f"wildcard import from {target_module}"))
                    elif alias.name in guarded_symbols:
                        findings.append((node.lineno, f"direct import of {target_module}.{alias.name}"))
        elif imports_target and isinstance(node, ast.Attribute) and node.attr in guarded_symbols:
            findings.append((node.lineno, f"attribute access .{node.attr} alongside {target_module} import"))
        elif imports_target and isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and node.args[1].value in guarded_symbols
            ):
                findings.append((node.lineno, f"getattr bypass for {node.args[1].value}"))
    return sorted(set(findings))


def test_authoritative_write_entrypoints_allow_only_authorized_callers(module_paths):
    for target_module, guarded_symbols, allowed_callers in _AUTHORITATIVE_WRITE_GATES:
        target_path = module_paths.get(target_module)
        defined_symbols: set[str] = set()
        if target_path is not None:
            target_tree = ast.parse(target_path.read_text(encoding="utf-8"), filename=str(target_path))
            defined_symbols = {
                node.name
                for node in target_tree.body
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            }
            for cls in target_tree.body:
                if isinstance(cls, ast.ClassDef):
                    defined_symbols.update(
                        item.name
                        for item in cls.body
                        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                    )

        violations: list[tuple[str, int, str]] = []
        authorized_hits: set[str] = set()
        for module, path in module_paths.items():
            package = module if path.name == "__init__.py" else module.rpartition(".")[0]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            hits = _find_guarded_symbol_uses(
                tree,
                package=package,
                target_module=target_module,
                guarded_symbols=guarded_symbols,
            )
            if module in allowed_callers:
                for _, reason in hits:
                    for sym in guarded_symbols:
                        if sym in reason:
                            authorized_hits.add(sym)
            elif hits:
                violations.extend((module, lineno, reason) for lineno, reason in hits)

        assert not violations, f"Unauthorized caller(s) of {target_module}: {violations}"
        present_guarded = guarded_symbols & defined_symbols
        if present_guarded:
            assert present_guarded <= authorized_hits, (
                f"Expected authorized gateway caller for {sorted(present_guarded - authorized_hits)}"
            )


@pytest.mark.parametrize(
    "module,source,expected_blocked",
    [
        # Positive controls: adapter calling the application entry or reading a backup.
        (
            "ergora.operations.services",
            "from ergora.operations.services import status\n"
            "status()\n",
            False,
        ),
        (
            "ergora.interfaces.web",
            "from ergora.operations import backups\nbackups.info(root)\n",
            False,
        ),
        # Negative controls: direct, relative, aliased, dynamic, getattr, and wildcard bypasses.
        (
            "ergora.operations.services",
            "from ergora.operations.backups import create\ncreate()\n",
            True,
        ),
        (
            "ergora.interfaces.web",
            "from ..operations.backups import restore as sneaky\nsneaky()\n",
            True,
        ),
        (
            "ergora.interfaces.cli",
            "import ergora.operations.backups as wf\nwf.create()\n",
            True,
        ),
        (
            "ergora.operations.services",
            "from . import backups as local_wf\ngetattr(local_wf, 'restore')()\n",
            True,
        ),
        (
            "ergora.graph.task_acceptance",
            "import importlib\nwf = importlib.import_module('ergora.operations.backups')\nwf.create()\n",
            True,
        ),
        (
            "ergora.operations.services",
            "from .backups import *\n",
            True,
        ),
    ],
)
def test_authoritative_write_gate_blocks_direct_relative_alias_getattr_and_wildcard_bypasses(
    module,
    source,
    expected_blocked,
):
    package = module.rpartition(".")[0]
    hits = _find_guarded_symbol_uses(
        ast.parse(source, filename=f"{module}.py"),
        package=package,
        target_module="ergora.operations.backups",
        guarded_symbols=frozenset({"create", "restore"}),
    )
    assert bool(hits) is expected_blocked, (module, hits)


def test_runtime_action_observations_has_no_dynamic_imports(module_imports, module_paths):
    target = "ergora.runtime.action_observations"
    assert "importlib" not in module_imports[target]
    tree = ast.parse(module_paths[target].read_text(encoding="utf-8"), filename=str(module_paths[target]))
    dynamic_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
            or (isinstance(node.func, ast.Name) and node.func.id in {"import_module", "__import__"})
        )
    ]
    assert not dynamic_calls, f"Unexpected dynamic import in {target}: lines {dynamic_calls}"


def test_cross_package_callers_use_public_runtime_clock_and_process_apis(module_paths):
    checks = (
        ("ergora.runtime.budget_clock", frozenset({"_clock"})),
        ("ergora.runtime.processes", frozenset({"_adopt_children", "_reap_children"})),
    )
    for target_module, forbidden_symbols in checks:
        violations: list[tuple[str, int, str]] = []
        for module, path in module_paths.items():
            if module == target_module:
                continue
            package = module if path.name == "__init__.py" else module.rpartition(".")[0]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            hits = _find_guarded_symbol_uses(
                tree,
                package=package,
                target_module=target_module,
                guarded_symbols=forbidden_symbols,
            )
            violations.extend((module, lineno, reason) for lineno, reason in hits)
        assert not violations, f"Cross-package private {target_module} usage: {violations}"
