"""Source hygiene and architecture boundaries for the test suite and control plane."""

import ast
import io
import json
import re
import sys
import tokenize
from datetime import date
from graphlib import CycleError, TopologicalSorter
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
        imports[module] = _import_names(ast.parse(path.read_bytes(), filename=str(path)), package)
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


def _check_directory_dag(dependencies, packages):
    def directory(module):
        if module == "ergora.__main__":
            return "<entrypoint>"
        owner = module if module in packages else module.rpartition(".")[0]
        return "<root>" if owner == "ergora" else owner

    graph = TopologicalSorter()
    for module, imports in sorted(dependencies.items()):
        source = directory(module)
        targets = {directory(name) for name in imports} - {source}
        graph.add(source, *sorted(targets))
    graph.prepare()


def test_source_directories_are_acyclic(local_dependencies, module_paths):
    packages = {module for module, path in module_paths.items() if path.name == "__init__.py"}
    _check_directory_dag(local_dependencies, packages)


def test_directory_dag_detects_cycles_between_individually_acyclic_modules():
    edges = {
        "ergora.__main__": {"ergora.app.ui.cli"},
        "ergora.app.ui.cli": {"ergora.app.core", "ergora.app.ui.render"},
        "ergora.app.core.worker": {"ergora._paths"},
    }
    packages = {"ergora.app.core"}
    _check_directory_dag(edges, packages)
    edges["ergora.app.core.worker"].add("ergora.app.ui.render")
    with pytest.raises(CycleError) as exc:
        _check_directory_dag(edges, packages)
    assert set(exc.value.args[1]) == {"ergora.app.core", "ergora.app.ui"}


@pytest.mark.parametrize("module,allowed", [
    ("ergora._paths", set()),
    ("ergora.identity", set()),
    ("ergora.stdio", set()),
    ("ergora.graph.kernel", set()),
    ("ergora.configuration.catalog", {"ergora._paths"}),
    ("ergora.configuration.validation", {"ergora._paths"}),
    ("ergora.storage.state", set()), ("ergora.storage.git_repository", set()), ("ergora.storage.verification_cache", set()),
    ("ergora.storage.git", {"ergora.storage.git_repository"}),
    ("ergora.storage.assets", {"ergora.identity"}),
    ("ergora.improvement.case_markdown", {"ergora.storage.assets"}),
    ("ergora.definitions.graph_contracts", set()),
    ("ergora.review.dags", {"ergora.definitions.graph_contracts"}), ("ergora.issues.identity", {"ergora.storage.urls"}),
    ("ergora.agents.checks.action_observations", set()),
    ("ergora.runtime.budget_clock", set()),
    ("ergora.evidence.handoff", {
        "ergora._paths", "ergora.configuration", "ergora.configuration.validation",
        "ergora.storage.assets", "ergora.storage.candidate_exports", "ergora.issues.identity",
    }),
    ("ergora.runtime.process.windows_job", set()),
    ("ergora.runtime.process.process_identity", set()),
    ("ergora.runtime.process.process_streams", set()),
    ("ergora.runtime.process.process_tree", {"ergora.runtime.process", "ergora.runtime.process.process_identity"}),
    ("ergora.runtime.process.subreaper", {"ergora._paths", "ergora.runtime.process", "ergora.runtime.process.process_identity"}),
    ("ergora.runtime.process.subreaper_child", {"ergora.runtime.process", "ergora.runtime.process.process_identity", "ergora.runtime.process.process_tree"}),
    ("ergora.runtime.process.detached_spawn", {"ergora.runtime.process", "ergora.runtime.process.subreaper"}),
    ("ergora.runtime.process.windows_command", {"ergora.runtime.process", "ergora.runtime.process.process_streams", "ergora.runtime.process.windows_job"}),
    ("ergora.runtime.process.processes", {
        "ergora.runtime.process", "ergora.runtime.process.process_identity", "ergora.runtime.process.process_streams", "ergora.runtime.process.process_tree",
        "ergora.runtime.process.subreaper", "ergora.runtime.process.windows_command",
    }),
    ("ergora.autopilot.policy.confirmation", set()),
    ("ergora.storage.run_context", {"ergora.identity"}),
    ("ergora.configuration.verification", {"ergora.storage.assets"}),
    ("ergora.execution.verification", {
        "ergora.configuration.verification", "ergora.storage.assets", "ergora.storage.git",
    }),
])
def test_foundations_do_not_depend_on_application_modules(local_dependencies, module_imports, module, allowed):
    forbidden_local = sorted(local_dependencies[module] - allowed)
    assert not forbidden_local, (
        f"Architecture boundary violation: foundation module {module!r} imported forbidden project target(s) "
        f"{forbidden_local} (allowed={sorted(allowed)}). "
        f"Authoritative owner: keep {module!r} pure/foundational; pass verified facts from callers instead of "
        f"importing higher layers. Re-run tests/test_architecture_boundaries.py."
    )
    if module in {
        "ergora.identity", "ergora.stdio",
        "ergora._paths", "ergora.configuration.catalog", "ergora.definitions.graph_contracts", "ergora.review.dags",
        "ergora.issues.identity", "ergora.autopilot.policy.confirmation",
        "ergora.agents.checks.action_observations", "ergora.runtime.budget_clock",
        "ergora.storage.git", "ergora.storage.git_repository", "ergora.storage.verification_cache",
        "ergora.storage.run_context",
        "ergora.execution.verification", "ergora.improvement.case_markdown", "ergora.storage.assets",
    }:
        external_roots = {name.split(".")[0] for name in module_imports[module]
                          if name.split(".")[0] != "ergora"}
        disallowed_external = sorted(external_roots - sys.stdlib_module_names)
        assert not disallowed_external, (
            f"Architecture boundary violation: stdlib-only foundation {module!r} imported non-stdlib target(s) "
            f"{disallowed_external}. Authoritative owner: {module!r} must use only the Python standard library; "
            f"move third-party I/O or parsing to an outer adapter. Re-run tests/test_architecture_boundaries.py."
        )


def _find_core_reverse_import_violations(local_dependencies: dict[str, set[str]]) -> list[tuple[str, list[str]]]:
    violations: list[tuple[str, list[str]]] = []
    for module, dependencies in sorted(local_dependencies.items()):
        if not (
            module.startswith("ergora.autopilot.state.")
            or module.startswith("ergora.autopilot.attempts.")
        ):
            continue
        bad = sorted(
            dep for dep in dependencies
            if dep == "ergora.operations.surface_telemetry"
            or dep.startswith("ergora.operations.surface_telemetry.")
            or dep == "ergora.interfaces"
            or dep.startswith("ergora.interfaces.")
        )
        if bad:
            violations.append((module, bad))
    return violations


def test_autopilot_state_and_attempts_do_not_import_telemetry_or_interfaces(local_dependencies):
    violations = _find_core_reverse_import_violations(local_dependencies)
    assert not violations, (
        f"Architecture boundary violation: core autopilot state/attempts module(s) imported forbidden telemetry or "
        f"interface target(s): {violations}. Authoritative owner: ergora.operations.surface_telemetry and "
        f"ergora.interfaces.* are outer read/entrypoint layers; emit facts from producers or fold in "
        f"ergora.operations.rsi_observability instead of importing them into state/attempts. "
        f"Re-run tests/test_architecture_boundaries.py."
    )


def test_core_reverse_import_boundary_detects_telemetry_and_interface_leaks():
    clean = {
        "ergora.autopilot.state._rounds": {"ergora.autopilot.policy.trial_custody"},
        "ergora.autopilot.attempts._completion": {"ergora.autopilot.policy.confirmation"},
        "ergora.operations.rsi_observability": {"ergora.operations.surface_telemetry"},
    }
    assert _find_core_reverse_import_violations(clean) == []
    leaky = {
        "ergora.autopilot.state._store": {"ergora.operations.surface_telemetry"},
        "ergora.autopilot.attempts._receipts": {"ergora.interfaces.terminal.session_cli"},
    }
    assert _find_core_reverse_import_violations(leaky) == [
        ("ergora.autopilot.attempts._receipts", ["ergora.interfaces.terminal.session_cli"]),
        ("ergora.autopilot.state._store", ["ergora.operations.surface_telemetry"]),
    ]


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
            leaked = sorted(dependencies & entry_points)
            assert not leaked, (
                f"Architecture boundary violation: application module {module!r} imported entrypoint target(s) "
                f"{leaked}. Authoritative owner: CLI/HTTP/TUI entrypoints live under ergora.interfaces.*; "
                f"move shared contracts to policy/state/operations and pass callbacks in. "
                f"Re-run tests/test_architecture_boundaries.py."
            )


def test_application_imports_only_public_dependencies(module_imports):
    public = sys.stdlib_module_names | {
        "ergora", "jsonschema", "justhtml", "nh3", "referencing", "yaml",
        "anyio", "fastapi", "mcp", "prompt_toolkit", "pydantic", "pynvml", "rich", "starlette", "uvicorn",
    }
    for module, names in module_imports.items():
        assert {name.partition(".")[0] for name in names} <= public, module
        assert not any(name.startswith("ergora.data.") for name in names), module



_AUTHORITATIVE_WRITE_GATES: tuple[tuple[str, frozenset[str], frozenset[str]], ...] = (
    (
        "ergora.configuration.registration_files",
        frozenset({"registration_io"}),
        frozenset({"ergora.configuration.registrations"}),
    ),
    (
        "ergora.agents.checks.check_operations",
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
        frozenset({"ergora.issues.writebacks", "ergora.interfaces.cli", "ergora.interfaces.http.web"}),
    ),
    (
        "ergora.operations.backups",
        frozenset({"create", "restore"}),
        frozenset({"ergora.operations.backups", "ergora.interfaces.cli"}),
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
    require_import: bool = True,
) -> list[tuple[int, str]]:
    """Return (lineno, reason) for direct, relative, aliased, wildcard, or getattr references to guarded symbols."""
    findings: list[tuple[int, str]] = []
    imports_target = not require_import or _imports_target_module(tree, package, target_module)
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

        assert not violations, (
            f"Architecture boundary violation: unauthorized caller(s) of guarded write gate {target_module!r}: "
            f"{violations}. Authoritative owner(s): {sorted(allowed_callers)}. Route writes through the authorized "
            f"gateway instead of calling {sorted(guarded_symbols)} directly. Re-run tests/test_architecture_boundaries.py."
        )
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
            "ergora.operations.tools",
            "from ergora.operations.tools import catalog\n"
            "catalog()\n",
            False,
        ),
        (
            "ergora.interfaces.http.web",
            "from ergora.operations import backups\nbackups.info(root)\n",
            False,
        ),
        # Negative controls: direct, relative, aliased, dynamic, getattr, and wildcard bypasses.
        (
            "ergora.operations.tools",
            "from ergora.operations.backups import create\ncreate()\n",
            True,
        ),
        (
            "ergora.interfaces.http.web",
            "from ...operations.backups import restore as sneaky\nsneaky()\n",
            True,
        ),
        (
            "ergora.interfaces.cli",
            "import ergora.operations.backups as wf\nwf.create()\n",
            True,
        ),
        (
            "ergora.operations.tools",
            "from . import backups as local_wf\ngetattr(local_wf, 'restore')()\n",
            True,
        ),
        (
            "ergora.graph.kernel",
            "import importlib\nwf = importlib.import_module('ergora.operations.backups')\nwf.create()\n",
            True,
        ),
        (
            "ergora.operations.tools",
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


def test_action_observations_has_no_dynamic_imports(module_imports, module_paths):
    target = "ergora.agents.checks.action_observations"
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
        ("ergora.runtime.process.processes", frozenset({"_adopt_children", "_reap_children"})),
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


def _import_names(tree: ast.Module, package: str) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            source = resolve_name("." * node.level + (node.module or ""), package)
            names.add(source)
            names.update(f"{source}.{alias.name}" for alias in node.names)
    return names


def _private_imports(module: str, names: set[str]) -> set[str]:
    forbidden = set()
    for name in names:
        root, *parts = name.split(".")
        if root != "ergora" or not parts or parts[0] == "_paths" or parts[:1] == module.split(".")[1:2]:
            continue
        if any(part.startswith("_") and not part.endswith("__") for part in parts):
            forbidden.add(name)
    return forbidden


def _comments(source: str):
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token


def _sunsets(source: str, today: date) -> list[int]:
    errors = []
    for token in _comments(source):
        for marker in re.finditer(r"\bSUNSET\b", token.string):
            stamp = re.match(r"\(remove-after-(\d{4}-\d{2}-\d{2})\)", token.string[marker.end():])
            if stamp:
                try:
                    if date.fromisoformat(stamp[1]) >= today:
                        continue
                except ValueError:
                    pass
            errors.append(token.start[0])
    return errors


def _writes_version(tree: ast.Module) -> bool:
    write = re.compile(r"""\bpragma\s+(?:\w+\s*\.\s*)?["'`\[]?user_version["'`\]]?\s*[=(]""", re.I)
    prose = {item.value for item in ast.walk(tree) if isinstance(item, ast.Expr)}
    return any(node not in prose and isinstance(node, ast.Constant) and isinstance(node.value, str) and write.search(node.value)
               for node in ast.walk(tree))


def _preset_control(tree: ast.Module, literals: set[str]) -> set[int]:
    sites: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            sites.extend((node.left, *node.comparators))
        elif isinstance(node, ast.If | ast.IfExp | ast.While):
            sites.append(node.test)
        elif isinstance(node, ast.Match):
            sites.extend(case.pattern for case in node.cases)
        elif isinstance(node, ast.Dict) and any(
            isinstance(value, ast.Name | ast.Attribute | ast.Lambda) for value in node.values
        ):
            sites.extend(key for key in node.keys if key is not None)
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Dict):
            sites.extend(key for key in node.value.keys if key is not None)
    return {item.lineno for site in sites for item in ast.walk(site)
            if isinstance(item, ast.Constant) and item.value in literals}


def test_production_boundaries():
    _check_production_boundaries(Path(ergora.__file__).parent)


def _check_production_boundaries(root):
    catalog = json.loads((root / "data/presets/presets.json").read_bytes())
    literals = set(catalog["presets"]) | {
        "root/plan", "root/execute", "root/review", "root/develop", "root/diagnose", "root/calibrate", "root/propose",
        "root/benchmark",
    }
    writers = set()
    today = date.today()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        module = "ergora." + ".".join(rel.with_suffix("").parts)
        names = _import_names(tree, module.rpartition(".")[0])
        private = _private_imports(module, names)
        assert not private, (
            f"Architecture boundary violation: module {module!r} imported cross-package private target(s) "
            f"{sorted(private)}. Authoritative owner: import only public symbols from sibling packages or move "
            f"shared logic to a public helper. Re-run tests/test_architecture_boundaries.py."
        )
        expired = _sunsets(source, today)
        assert not expired, (
            f"Architecture boundary violation: module {module!r} has expired/malformed SUNSET marker(s) at lines "
            f"{expired}. Remove the retired compatibility path or update the sunset plan."
        )
        if _writes_version(tree):
            writers.add(rel.as_posix())
        if (rel.parts[0] in {"graph", "runtime", "storage", "execution", "autopilot", "review"}
                or rel.parts[:2] == ("agents", "checks")):
            violations = _preset_control(tree, literals)
            assert not violations, (
                f"Architecture boundary violation: core module {module!r} branched on bundled preset literal(s) at "
                f"line(s) {sorted(violations)}. Authoritative owner: workflow/preset metadata in data/presets/ and "
                f"definitions/graph_contracts.py; branch on admitted contract capabilities instead of preset names."
            )
    assert writers == {"storage/state.py"}, (
        f"Architecture boundary violation: PRAGMA user_version writer(s)={sorted(writers)}. "
        f"Authoritative owner: 'storage/state.py' only. Move schema migrations into src/ergora/storage/state.py."
    )


@pytest.mark.parametrize("source,blocked", [
    ("from ..storage.state import _open as start", True),
    ("import ergora.storage._cache", True),
    ("from ergora.storage import _cache", True),
    ("from .local import _helper", False),
    ("from ergora._paths import DATA_ROOT", False),
    ("from ergora import __version__", False),
    ("from ergora.storage import state as _state", False),
])
def test_private_import_contract(source, blocked):
    imports = _import_names(ast.parse(source), "ergora.graph")
    assert bool(_private_imports("ergora.graph.runner", imports)) is blocked


def test_large_module_preserves_storage_ownership(tmp_path):
    (tmp_path / "data/presets").mkdir(parents=True)
    (tmp_path / "data/presets/presets.json").write_text('{"presets": {}}')
    (tmp_path / "storage").mkdir()
    write_version = 'db.execute("PRAGMA user_version = 1")\n'
    (tmp_path / "storage/state.py").write_text(write_version)
    source = "def classify(code):\n" + "".join(
        f"    if code == {i}:\n        return 'case-{i}'\n" for i in range(500)
    )
    module = tmp_path / "classifier.py"
    module.write_text(source)
    _check_production_boundaries(tmp_path)
    module.write_text(source + write_version)
    with pytest.raises(AssertionError, match="classifier.py"):
        _check_production_boundaries(tmp_path)


@pytest.mark.parametrize("source,blocked", [
    ("if name == 'sample': run()", True), ("if name in ('root/plan',): run()", True),
    ("match name:\n case 'sample': run()", True), ("dispatch = {'sample': run}", True),
    ("'sample'\nraise ValueError('sample')", False), ("registry = {'sample': {'id': 'sample'}}", False),
    ("REGISTRY = {'sample': run}\nREGISTRY[name]()", True),
    ("if 'sample' in definition.get('templates', ()): run()", True),
])
def test_preset_contract(source, blocked):
    assert bool(_preset_control(ast.parse(source), {"sample", "root/plan"})) is blocked


@pytest.mark.parametrize("source,blocked", [
    ("# SUNSET(remove-after-2030-01-01)", True), ("# SUNSET(remove-after-2030-01-02)", False),
    ("# SUNSET(remove-after-2030-02-31)", True), ("# SUNSET(later)", True),
    ("text = 'SUNSET(later)'", False),
])
def test_sunset_contract(source, blocked):
    assert bool(_sunsets(source, date(2030, 1, 2))) is blocked


@pytest.mark.parametrize("statement,blocked", [
    ('db.execute(f"PRAGMA user_version={n}")', True), ('db.execute("pragma main.user_version (3)")', True),
    ('db.execute("PRAGMA user_version")', False),
])
def test_version_contract(statement, blocked):
    assert _writes_version(ast.parse(statement)) is blocked


_HTTP_GATES = {
    "urllib.request": frozenset({
        "urlopen", "urlretrieve", "build_opener", "install_opener", "OpenerDirector", "ProxyHandler",
        "HTTPHandler", "HTTPSHandler", "getproxies", "getproxies_environment",
    }),
    "http.client": frozenset({"HTTPConnection", "HTTPSConnection"}),
}


def _http_transport_violations(tree, module):
    return [hit for target, symbols in _HTTP_GATES.items() for hit in _find_guarded_symbol_uses(
        tree, package=module.rpartition(".")[0], target_module=target, guarded_symbols=symbols,
        require_import=False,
    )]


@pytest.mark.parametrize("statement,blocked", [
    ("from urllib.request import *", True),
    ("from http.client import *", True),
    ("from urllib.request import urlopen as fetch", True),
    ("import urllib.request as req; getattr(req, 'urlopen')", True),
    ("from http import client as c; c.HTTPSConnection", True),
    ("from urllib.request import Request", False),
    ("from http.client import HTTPConnection", True),
    ("class _UnixConnection(http.client.HTTPConnection): pass", True),
    ("class Other(http.client.HTTPConnection): pass", True),
    ("class _UnixConnection(http.client.HTTPConnection): other = http.client.HTTPConnection", True),
    ("class _UnixConnection(factory(http.client.HTTPConnection)): pass", True),
    *((f"urllib.request.{name}", True) for name in (
        "urlopen", "build_opener", "install_opener", "OpenerDirector", "HTTPHandler", "HTTPSHandler",
        "getproxies", "getproxies_environment", "ProxyHandler", "urlretrieve",
    )),
])
def test_http_transport_scanner_contract(statement, blocked):
    tree = ast.parse(statement)
    assert bool(_http_transport_violations(tree, "ergora.operations.tools")) is blocked


def test_outbound_http_transport_is_centralized_in_storage_urls(module_paths):
    offenders = [(module, line, reason) for module, path in module_paths.items() if module != "ergora.storage.urls"
                 for line, reason in _http_transport_violations(ast.parse(path.read_bytes()), module)]
    assert not offenders, f"Outbound HTTP transport must route through storage/urls.py: {offenders}"
