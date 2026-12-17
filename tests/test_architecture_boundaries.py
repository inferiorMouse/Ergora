"""Source hygiene and architecture boundaries for the test suite and control plane."""

import ast
import io
import json
import re
import sys
import tokenize
from collections import Counter
from datetime import date
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest

import ergora

_BROAD_ERRORS = {"ValueError", "TypeError", "RuntimeError", "OSError", "Exception", "BaseException"}
_CATCH_ALL = {"", ".*", ".+", "^.*$", "^.+$"}


def _patch_target(call, patchers):
    """Normalize literal string and object forms to receiver.attribute."""
    match call.func:
        case ast.Name(id="patch") | ast.Attribute(attr="patch"):
            dotted = True
        case ast.Attribute(value=ast.Name(id=name), attr="setattr") if name in patchers:
            dotted = False
        case ast.Attribute(value=ast.Name(id="patch") | ast.Attribute(attr="patch"), attr="object"):
            dotted = False
        case _:
            return None

    keywords = {kw.arg: kw.value for kw in call.keywords}
    owner = call.args[0] if call.args else keywords.get("target")
    if isinstance(owner, ast.Constant) and isinstance(owner.value, str):
        return owner.value
    if dotted or owner is None:
        return None
    attr = call.args[1] if len(call.args) > 1 else keywords.get("attribute", keywords.get("name"))
    if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
        return f"{ast.unparse(owner)}.{attr.value}"
    return None


class _TestHygiene(ast.NodeVisitor):
    def __init__(self, file):
        self.file = file
        self.long_tests = []
        self.patches = Counter()
        self.bare = set()
        self.violations = []
        self.scope = []
        self.locals = {Path(file).stem, "sys.modules[__name__]", "__main__"}
        self.patchers = {"monkeypatch"}
        self.captures = {}
        self.pytest_modules = {"pytest"}
        self.raises_names = set()

    def visit_Module(self, node):
        # Pytest calls tests after the entire module, including later helpers, loads.
        self.locals.update(stmt.name for stmt in node.body
                           if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef))
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef):
        self.locals.add(node.name)
        if node.name == "_init_git_repo" and not self.file.startswith("fixtures/"):
            self.violations.append(f"{self.file}:{node.lineno} use the shared Git fixture")
        if node.name.startswith("test_"):
            length = (node.end_lineno or node.lineno) - node.lineno + 1
            symbol = ".".join([*self.scope, node.name])
            if length > 250:
                self.violations.append(f"{self.file}:{symbol} spans {length} lines")
            elif length > 150:
                self.long_tests.append(f"{self.file}:{symbol}")
        self._visit_scope(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self.locals.add(node.name)
        self._visit_scope(node)

    def _visit_scope(self, node):
        self.scope.append(node.name)
        imports = self.pytest_modules, self.raises_names
        self.pytest_modules, self.raises_names = self.pytest_modules.copy(), self.raises_names.copy()
        outer = self.locals, self.patchers, self.captures
        self.locals, self.patchers, self.captures = self.locals.copy(), self.patchers.copy(), {}
        self.generic_visit(node)
        self.locals, self.patchers, self.captures = outer
        self.pytest_modules, self.raises_names = imports
        self.scope.pop()

    def visit_Import(self, node):
        self.pytest_modules.update(alias.asname or alias.name for alias in node.names if alias.name == "pytest")
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        if node.module == "pytest" and not node.level:
            self.raises_names.update(alias.asname or alias.name for alias in node.names if alias.name == "raises")
        self.generic_visit(node)

    def visit_withitem(self, node):
        self.generic_visit(node)
        call, target = node.context_expr, node.optional_vars
        if isinstance(call, ast.Call) and isinstance(target, ast.Name):
            if isinstance(call.func, ast.Attribute) and call.func.attr == "context":
                receiver = ast.unparse(call.func.value)
                if receiver in self.patchers or receiver == "pytest.MonkeyPatch":
                    self.patchers.add(target.id)
            if call in self.bare:
                self.captures[target.id] = call

    def visit_Name(self, node):
        # A later capture or assignment cannot satisfy an earlier, unused capture.
        if node.id in self.captures:
            capture = self.captures.pop(node.id)
            if isinstance(node.ctx, ast.Load):
                self.bare.discard(capture)
        self._check_measurement(node, node.id)

    def visit_Attribute(self, node):
        self._check_measurement(node, node.attr)
        self.generic_visit(node)

    def visit_alias(self, node):
        self._check_measurement(node, node.name)

    def _check_measurement(self, node, name):
        if name == "_serialized_response_bytes":
            self.violations.append(f"{self.file}:{node.lineno} measure the serialized bytes independently")

    def visit_Call(self, node):
        match node.func:
            case ast.Attribute(value=ast.Name(id=name), attr="raises") if name in self.pytest_modules:
                self._check_raises(node)
            case ast.Name(id=name) if name in self.raises_names:
                self._check_raises(node)
            case ast.Name(id="getattr") if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                self._check_measurement(node, node.args[1].value)
            case _:
                if target := _patch_target(node, self.patchers):
                    owner, _, name = target.rpartition(".")
                    if (owner and owner not in self.locals and owner.partition(".")[0] not in self.locals
                            and not owner.startswith("tests.")
                            and name.startswith("_") and not (name.startswith("__") and name.endswith("__"))):
                        self.patches[f"{self.file}::{target}"] += 1
        self.generic_visit(node)

    def _check_raises(self, call):
        keywords = {kw.arg: kw.value for kw in call.keywords}
        pattern = keywords.get("match")
        if isinstance(pattern, ast.Constant) and pattern.value in _CATCH_ALL:
            self.violations.append(f"{self.file}:{call.lineno} catch-all pytest.raises match")
        if pattern is not None and not (isinstance(pattern, ast.Constant) and pattern.value is None):
            return
        expected = call.args[0] if call.args else keywords.get("expected_exception")
        if expected is not None:
            errors = expected.elts if isinstance(expected, ast.Tuple) else [expected]
            if any(ast.unparse(item).removeprefix("builtins.") in _BROAD_ERRORS for item in errors):
                self.bare.add(call)


def _measure_hygiene(root):
    long_tests, patches, bare, violations = [], Counter(), {}, []
    for path in sorted(root.rglob("*.py")):
        file = path.relative_to(root).as_posix()
        scan = _TestHygiene(file)
        scan.visit(ast.parse(path.read_bytes(), filename=file))
        long_tests.extend(scan.long_tests)
        patches.update(scan.patches)
        if scan.bare:
            bare[file] = len(scan.bare)
        violations.extend(scan.violations)
    assert not violations, "\n".join(violations)
    return sorted(long_tests), dict(patches), bare


def test_suite_hygiene():
    root = Path(__file__).parent
    baseline = json.loads((root / "architecture/test_hygiene_baseline.json").read_bytes())
    long_tests, patches, bare = _measure_hygiene(root)
    # Exact equality also rejects stale allowances. Reviewed seams stay counted.
    assert long_tests == baseline["long_tests_150_to_250"]
    assert patches == baseline["literal_private_patches"]
    assert bare == baseline["uncaptured_bare_raises"]
    assert set(baseline["reviewed_fault_seams"]) <= patches.keys()


def test_literal_patch_hygiene_distinguishes_local_helpers_and_context_aliases():
    scan = _TestHygiene("test_case.py")
    scan.visit(ast.parse("""
def test_case(monkeypatch):
    patch("service._save")
    mock.patch.object(service, "_save")
    monkeypatch.setattr("service._save", injected)
    with monkeypatch.context() as cut:
        cut.setattr(service, "_save", injected)
        cut.setattr(service, "__enter__", injected)
        cut.setattr(Fake, "_helper", injected)
        with cut.context() as nested:
            nested.setattr(service, "_save", injected)
    patch("test_case._helper")
    monkeypatch.setattr(sys.modules[__name__], "_helper", injected)
    unrelated.setattr(service, "_save", injected)

class Fake:
    pass
"""))
    assert dict(scan.patches) == {"test_case.py::service._save": 5}


def test_raises_hygiene_tracks_pytest_aliases_only_in_their_scope():
    scan = _TestHygiene("test_case.py")
    scan.visit(ast.parse("""
import pytest as pt
from pytest import raises

def test_case():
    from pytest import raises as expect
    pt.raises(ValueError)
    raises(TypeError)
    expect(RuntimeError)
    expect(KeyError, match=".*")
    pt.raises(OSError, match="busy")
    with raises(OSError) as error:
        check(error)

def test_other():
    from other import raises as expect
    expect(ValueError)
    other.raises(ValueError, match=".*")
"""))
    assert {ast.unparse(call) for call in scan.bare} == {"pt.raises(ValueError)", "raises(TypeError)", "expect(RuntimeError)"}
    assert len(scan.violations) == 1 and "catch-all" in scan.violations[0]


def test_raises_hygiene_requires_a_used_capture_or_specific_match():
    scan = _TestHygiene("test_case.py")
    scan.visit(ast.parse("""
def test_case():
    with pytest.raises((KeyError, ValueError), match=None):
        run()
    with pytest.raises(TypeError) as exc:
        run()
    with pytest.raises(RuntimeError) as exc:
        run()
    with pytest.raises((ValueError, OSError)) as other:
        run()
    for error in (exc, other):
        check(error)
    with pytest.raises(OSError, match="busy"):
        run()
    with pytest.raises(Exception) as unused:
        run()

def test_other(unused):
    check(unused)
    with pytest.raises(expected_exception=BaseException):
        run()
"""))
    assert {ast.unparse(call) for call in scan.bare} == {
        "pytest.raises((KeyError, ValueError), match=None)", "pytest.raises(TypeError)",
        "pytest.raises(Exception)", "pytest.raises(expected_exception=BaseException)",
    }


@pytest.mark.parametrize("pattern", ["", ".*", ".+", "^.*$", "^.+$"])
def test_raises_hygiene_rejects_catch_all_even_for_captured_narrow_errors(pattern):
    scan = _TestHygiene("test_case.py")
    scan.visit(ast.parse(f"with pytest.raises(KeyError, match={pattern!r}) as exc: check(exc)"))
    assert scan.violations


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
    ("ergora.storage.state", set()), ("ergora.storage.git_repository", set()),
    ("ergora.storage.git", {"ergora.storage.git_repository"}),
    ("ergora.graph.signed_notice", {"ergora.storage.assets"}),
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
    ("ergora.configuration.verification", {"ergora.storage.assets"}),
    ("ergora.execution.verification", {
        "ergora.configuration.verification", "ergora.storage.assets", "ergora.storage.git",
    }),
])
def test_foundations_do_not_depend_on_application_modules(local_dependencies, module_imports, module, allowed):
    assert local_dependencies[module] <= allowed, (module, local_dependencies[module] - allowed)
    if module in {
        "ergora.graph.signed_notice", "ergora.identity", "ergora.stdio",
        "ergora._paths", "ergora.configuration.catalog", "ergora.definitions.graph_contracts", "ergora.review.dags",
        "ergora.issues.identity",
        "ergora.agents.checks.action_observations", "ergora.runtime.budget_clock",
        "ergora.storage.git", "ergora.storage.git_repository",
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
    (
        "ergora.operations.services",
        frozenset({"control"}),
        frozenset({"ergora.operations.services", "ergora.interfaces.cli", "ergora.interfaces.http.web"}),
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
    allowed_attributes: frozenset[ast.expr] = frozenset(),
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
        elif imports_target and isinstance(node, ast.Attribute) and node.attr in guarded_symbols and node not in allowed_attributes:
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
            "ergora.interfaces.http.web",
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


def _sloc(source: str) -> int:
    comments = {token.start[0] for token in _comments(source) if not token.line[:token.start[1]].strip()}
    return sum(bool(line.strip()) and number not in comments for number, line in enumerate(source.split("\n"), 1))


def _ratchet_errors(sizes: dict[str, int], caps: dict[str, int]) -> set[str]:
    return {path for path, size in sizes.items() if size > caps.get(path, 600)} | {
        path for path, cap in caps.items() if sizes.get(path, 0) <= 600 or cap - sizes[path] >= 50
    }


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


# Module names cover both definitions and imports. Source patterns also cover embedded commands.
_TOMBSTONES = (
    ("autopilot/**/*.py", r"\b(?:_render_projected_upstream_lines|_extract_embedded_receipt_from_head|"
                          r"verify_and_extract_embedded_receipt|_resume_missing_capture_sidecar|_finish_git_process)\b"),
    ("data/presets/presets.json", r'"historical_(?:coverage|leaf_projections|preset_ids)"\s*:'),
    ("data/presets/presets.json", r'"(?:training-optimization|optimization-report|training-flow-map)"\s*:'),
    ("**/*", r"state_sha256|state\.json|leaf-bindings\.json|timeout-policies\.json|events\.jsonl",
     {"agents/backend_adapters/deepseek.py": "native-events.jsonl", "data/drivers/deepseek.py": "native-events.jsonl"}),
    ("**/*.py", r"\bRENDER_POLICY_V2\b"),
    ("**/*.py", r"""(?:[A-Za-z_]\w*\s*(?::\s*str\s*)?=\s*["']root/(?:plan|execute|review|develop|diagnose|calibrate|propose|benchmark)["']"""
                r"|\b(?:_DependencyResolver|dependencies_ready|_effective_max_concurrency|_fail_from_remaining_terminal_leaf|"
                r"_round_projection|_round_concurrency|_branch_blocks|_unavailable_root_outputs|"
                r"_first_failed_or_cancelled_remaining_leaf|_select_primary_failure|_finalize_window_failure_locked|"
                r"_pause_first_after_checkpoint_locked|_finish_reconciled_entries|revision_leaves|is_optimization_loop|_preset_budget_kind)\b)"),
    ("modules", {
        "agents.a2a_client", "agents.a2a_codex_peer", "autopilot._workspace", "graph.durable_temporal",
        "graph.temporal_history", "interfaces.animation_importer", "interfaces.animations",
    }),
    ("**/*.py", r"\b(?:_is_legacy_serial_run|_allow_historical_omitted_provenance|_historical_review_report_rows|"
                r"_scan_sealed_workspace_artifact|RENDER_POLICY_V1|RENDER_POLICY_V3|historical_usage)\b"),
)


def test_production_boundaries():
    root = Path(ergora.__file__).parent
    catalog = json.loads((root / "data/presets/presets.json").read_bytes())
    literals = set(catalog["presets"]) | {
        "root/plan", "root/execute", "root/review", "root/develop", "root/diagnose", "root/calibrate", "root/propose",
        "root/benchmark",
    }
    caps = json.loads(Path(__file__).with_name("architecture").joinpath("sloc_ratchet.json").read_bytes())
    sizes, writers, modules = {}, set(), set()
    today = date.today()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        module = "ergora." + ".".join(rel.with_suffix("").parts)
        names = _import_names(tree, module.rpartition(".")[0])
        modules.update({module, *names})
        modules.update(node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                       and isinstance(node.value, str) and node.value.startswith("ergora."))
        private = _private_imports(module, names)
        assert not private, (module, private)
        sizes[rel.as_posix()] = _sloc(source)
        expired = _sunsets(source, today)
        assert not expired, (module, expired)
        if _writes_version(tree):
            writers.add(rel.as_posix())
        if (rel.parts[0] in {"graph", "runtime", "storage", "execution", "autopilot", "review"}
                or rel.parts[:2] == ("agents", "checks")):
            violations = _preset_control(tree, literals)
            assert not violations, (module, violations)
    assert writers == {"storage/state.py"}
    errors = _ratchet_errors(sizes, caps)
    assert not errors, {name: (sizes.get(name), caps.get(name, 600)) for name in errors}
    for glob, pattern, *exceptions in _TOMBSTONES:
        if isinstance(pattern, set):
            assert glob == "modules"
            for retired in pattern:
                name = "ergora." + retired
                assert not any(item == name or item.startswith(name + ".") for item in modules), name
            continue
        allowed = exceptions[0] if exceptions else {}
        for path in root.glob(glob):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            source = path.read_text(encoding="utf-8", errors="ignore")
            if filename := allowed.get(path.relative_to(root).as_posix()):
                source = source.replace(filename, "")
            assert not re.search(pattern, source), (path, pattern)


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


@pytest.mark.parametrize("lines,cap,blocked", [
    (600, None, False), (601, None, True), (701, 700, True), (651, 700, False),
    (650, 700, True), (600, 601, True), (601, 601, False),
])
def test_size_contract(lines, cap, blocked):
    source = '"""text\n# still a docstring\n"""\n\n  # ignored\n' + "x = 1  # inline\n" * (lines - 3)
    size = _sloc(source)
    assert size == lines
    assert bool(_ratchet_errors({"a.py": size}, {} if cap is None else {"a.py": cap})) is blocked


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
    allowed = frozenset(
        base for node in tree.body
        if module == "ergora.operations.services" and isinstance(node, ast.ClassDef) and node.name == "_UnixConnection"
        for base in node.bases if ast.unparse(base) == "http.client.HTTPConnection"
    )
    return [hit for target, symbols in _HTTP_GATES.items() for hit in _find_guarded_symbol_uses(
        tree, package=module.rpartition(".")[0], target_module=target, guarded_symbols=symbols,
        allowed_attributes=allowed, require_import=False,
    )]


@pytest.mark.parametrize("statement,blocked", [
    ("from urllib.request import *", True),
    ("from http.client import *", True),
    ("from urllib.request import urlopen as fetch", True),
    ("import urllib.request as req; getattr(req, 'urlopen')", True),
    ("from http import client as c; c.HTTPSConnection", True),
    ("from urllib.request import Request", False),
    ("from http.client import HTTPConnection", True),
    ("class _UnixConnection(http.client.HTTPConnection): pass", False),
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
    assert bool(_http_transport_violations(tree, "ergora.operations.services")) is blocked
    assert bool(_http_transport_violations(tree, "ergora.operations.other")) is (blocked or "_UnixConnection" in statement)


def test_outbound_http_transport_is_centralized_in_storage_urls(module_paths):
    offenders = [(module, line, reason) for module, path in module_paths.items() if module != "ergora.storage.urls"
                 for line, reason in _http_transport_violations(ast.parse(path.read_bytes()), module)]
    assert not offenders, f"Outbound HTTP transport must route through storage/urls.py: {offenders}"
