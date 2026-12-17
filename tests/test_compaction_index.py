"""Whole-head caller evidence, normalized clones and atomic review publication."""

import ast
import hashlib
import json
import multiprocessing as mp
import os
import subprocess
import sys
import warnings
from pathlib import Path
from textwrap import indent

import pytest
from fixtures.git_support import commit_files, init_git_repo

from ergora._paths import IMPORT_ROOT
from ergora.interfaces import cli
from ergora.review import compaction_scan, compaction_signals, hygiene, topology
from ergora.review.compaction_index import build_compaction_index
from ergora.storage.assets import canonical_json_bytes
from ergora.storage.git import GitMaterials

_FUNCTION = """\
def accumulate(values):
    total = 0
    seen = 0
    for value in values:
        if value > 5:
            total += value
            seen += 1
    average = total / seen
    return average
"""


@pytest.fixture
def history(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {
        "pkg/core.py": "def existing(): return 1\n",
        "consumer/main.py": "import pkg.core as api\napi.existing()\napi.existing()\n",
        "consumer/loader.py": """\
from pkg.core import via_import as alias
getattr(api, "lookup")()
importlib.import_module("pkg.plugin")
entry_points(name="hook")
""",
        "pkg/unchanged.py": _FUNCTION.replace("accumulate", "original"),
        "other/unrelated.py": _FUNCTION,
        "tests/test_untouched.py": "def test_api(): api.tested()\n",
    })
    head = commit_files(repo, "implement API", {
        "pkg/core.py": """\
__all__ = ["exported"]
def existing(): return 2
def unused(): return 1
def recursive(): return recursive()
def tested(): pass
def via_import(): pass
def exported(): pass
@app.route("/")
async def serve(): pass
def lookup(): pass
def plugin(): pass
def hook(): pass
def helper(value): return value + 1
def forward(value):
    "Relay the input."
    return helper(value)
def transformed(value): return helper(value + 1)
def reversed_args(x, y): return combine(y, x)
def variadic(a, *args, mode, **kwargs):
    return dispatch(a, *args, mode=mode, **kwargs)

class Client:
    def __init__(self): pass
    async def fetch(self, key): return self.backend.read(key)
    def method(self): pass
""" + _FUNCTION,
        "pkg/use.py": """\
from pkg.core import forward
forward(3)
client.fetch(1)
""" + _FUNCTION.replace("accumulate", "process").replace("value", "number").replace("5", "42"),
        "pkg/different.py": _FUNCTION.replace("accumulate", "subtract").replace("total +=", "total -="),
        "tests/test_new.py": "def test_client(): client.method()\n",
        "notes.txt": "unused()\n",
    })
    (repo / "consumer/main.py").write_text("unused()\n", encoding="utf-8")
    (repo / "pkg/core.py").write_text("invalid syntax!\n", encoding="utf-8")
    return repo, base, head


def test_head_references_include_untouched_and_test_callers(history):
    result = build_compaction_index(*history, limits={"max_files": 1})
    symbols = {item["qualname"]: item for item in result["symbols"]}
    dead = {item["qualname"] for item in result["dead_candidates"]}
    assert {"recursive", "unused"} <= dead
    assert not {"test_client", "test_api"} & symbols.keys()
    assert symbols["helper"]["classification"] == "live_internal"
    assert symbols["helper"]["callers"] == ["pkg/core.py"]
    assert symbols["via_import"]["classification"] == "live_external"
    assert symbols["existing"]["classification"] == "live_external"
    assert symbols["existing"]["callers"] == ["consumer/main.py"]
    assert symbols["tested"]["classification"] == symbols["Client.method"]["classification"] == "test_only_callers"
    assert symbols["tested"]["test_callers"] == ["tests/test_untouched.py"]
    assert symbols["Client.method"]["test_callers"] == ["tests/test_new.py"]
    external = {result["symbols"][entry["symbol_index"]]["qualname"]: entry["caller_files"]
                for entry in result["cross_slice_callers"]}
    assert external["existing"] == ["consumer/main.py"]
    assert external["forward"] == external["Client.fetch"] == ["pkg/use.py"]
    assert "helper" not in external
    warnings = {result["symbols"][s["symbol_index"]]["qualname"]: s["dynamic_reasons"]
                for s in result["dynamic_entrypoint_warnings"]}
    assert warnings == {"exported": ["__all__"], "serve": ["decorator"], "Client.__init__": ["dunder"],
                        "lookup": ["getattr"], "plugin": ["import_module"], "hook": ["entry_points"]}
    assert all(symbols[name]["classification"] == "dynamic_entrypoint" for name in warnings)
    assert not dead.intersection({*warnings, *external})
    assert result["stats"]["python_files"] == 9
    assert result["stats"]["test_files"] == 2


def test_clone_scope_operators_and_passthrough_arguments(history):
    result = build_compaction_index(*history, limits={"max_files": 1})
    cluster, = result["clone_clusters"]
    assert cluster["scope"] == "prod"
    assert {(item["path"], item["qualname"]) for item in cluster["occurrences"]} == {
        ("pkg/core.py", "accumulate"), ("pkg/use.py", "process"), ("pkg/unchanged.py", "original"),
    }
    assert all(item["statement_count"] == 8 and item["end_lineno"] - item["lineno"] == 8
               for item in cluster["occurrences"])
    wrappers = {item["wrapper"]: (item["target"], item["caller_count"]) for item in result["shallow_wrappers"]}
    assert wrappers == {"forward": ("helper", 1), "Client.fetch": ("self.backend.read", 1),
                        "variadic": ("dispatch", 0)}
    slices = {item["paths"][0]: item for item in result["slices"]}
    assert slices["pkg/use.py"]["depends_on"] == [slices["pkg/core.py"]["id"]]
    assert slices["pkg/use.py"]["clone_count"] == slices["pkg/core.py"]["clone_count"] == 1
    assert slices["pkg/core.py"]["wrapper_count"] == 3
    assert sum(s["dead_count"] for s in slices.values()) == len(result["dead_candidates"])


def test_same_slice_calls_nested_clone_ranking_and_test_wrapper(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"src/lib/old.py": _FUNCTION})
    outer = "def outer():\n" + indent(_FUNCTION, "    ") + "    return accumulate\n"
    head = commit_files(repo, "add", {
        "src/lib/a.py": outer,
        "src/lib/b.py": outer.replace("outer", "make") + "from lib.a import outer\n",
        "tests/helpers.py": "def relay(item): return run(item)\n",
        "tests/check.py": "relay(1)\n",
    })
    result = build_compaction_index(repo, base, head)
    assert result["slice_count"] == 1
    assert {s["qualname"]: s["classification"] for s in result["symbols"]} == {
        "outer": "live_internal", "make": "dead_candidate",
    }
    assert result["cross_slice_callers"] == []
    first, second = result["clone_clusters"]
    assert first["redundant_statements"] > second["redundant_statements"]
    assert {s["qualname"] for s in first["occurrences"]} == {
        "accumulate", "outer.<locals>.accumulate", "make.<locals>.accumulate",
    }
    wrapper, = result["shallow_wrappers"]
    assert (wrapper["wrapper"], wrapper["caller_count"]) == ("relay", 1)


def test_cli_publishes_exact_plan_slices_and_index_once(history, tmp_path, capsys):
    repo, base, head = history
    out = tmp_path / "reports" / "review"
    args = ["run", "review", "compaction-index", "--repo", str(repo), "--base", base[:12], "--head", "HEAD",
            "--out", str(out), "--max-files", "1", "--json"]
    assert cli.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    payload = (out / "compaction-index.json").read_bytes()
    assert payload == canonical_json_bytes(result)
    assert result == build_compaction_index(*history, limits={"max_files": 1})
    assert (result["schema_version"], result["base"], result["head"]) == (1, base, head)
    plan = (out / "plan.json").read_bytes()
    assert hashlib.sha256(plan).hexdigest() == result["plan_sha256"]
    groups = json.loads(plan)["slices"]
    assert len(groups) == result["slice_count"] == 5
    assert [s["id"] for s in groups] == [s["id"] for s in result["slices"]]
    for group in groups:
        prefix = out / "slices" / group["id"]
        assert json.loads(prefix.with_suffix(".json").read_bytes())["depends_on"] == group["depends_on"]
        assert hashlib.sha256(prefix.with_suffix(".patch").read_bytes()).hexdigest() == group["patch_sha256"]
    assert cli.main(args) == 2
    assert "already exists" in capsys.readouterr().err
    assert (out / "compaction-index.json").read_bytes() == payload


def test_incomplete_python_coverage_is_bounded_and_preserves_valid_peers(tmp_path):
    repo = tmp_path / "repo"
    huge = "#" * (1024 * 1024 + 1)
    warning = "pattern = '\\q'\n"
    base = init_git_repo(repo, {
        "old.py": "def broken(:", "big.py": huge, "client.py": "api.live()\n",
        "core.py": warning, **{f"bad/{n}.py": "if :" for n in range(35)},
    })
    (repo / "encoding.py").write_bytes(b"\xff")
    subprocess.run(["git", "add", "encoding.py"], cwd=repo, check=True)
    head = commit_files(repo, "add", {
        "old.py": "def fixed(): pass\n", "tests/test_negative.py": "if :",
        "new.py": huge, "core.py": warning + "def live(): pass\n",
    })
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = build_compaction_index(repo, base, head, out_dir=tmp_path / "out")
    assert not [w for w in caught if issubclass(w.category, SyntaxWarning | DeprecationWarning)]
    assert result["changed_python_files"] == 5 and result["non_python_changed_files"] == 0
    assert result["stats"]["skipped_python_files"] == 40
    assert 0 < len(json.dumps(result["limitations"])) < 2000
    assert all(p in str(result["limitations"]) for p in ("old.py", "new.py", "encoding.py", "test_negative.py"))
    symbols = {item["name"]: item for item in result["symbols"]}
    assert symbols["live"]["callers"] == ["client.py"]
    assert symbols["fixed"]["diff_provenance"] == "unknown_base"
    assert result["test_hygiene"]["status"] == "error"
    assert result["test_hygiene"]["analyzed_paths"] == 0
    assert result["test_hygiene"]["omitted_paths"] == 1


@pytest.mark.parametrize(("failure", "status"), [
    ("syntax", "error"), ("oversized", "unavailable"), ("mixed", "partial"),
])
def test_deleted_last_python_sources_propagate_base_coverage(tmp_path, failure, status):
    repo = tmp_path / "repo"
    files = {"bad.py": "#" * (1024**2 + 1) if failure == "oversized" else "def broken(:"}
    if failure == "mixed":
        files["valid.py"] = "pass\n"
    base = init_git_repo(repo, files)
    subprocess.run(["git", "rm", "-q", "--", *files], cwd=repo, check=True)
    head = commit_files(repo, "remove Python", {"readme.md": "docs only"})
    coverage = build_compaction_index(repo, base, head)["coverage"]
    assert coverage["analyzed_paths"] == coverage["eligible_paths"] == 0
    assert coverage["base"]["analyzed_paths"] == len(files) - 1
    assert coverage["base"]["omitted_paths"] == 1
    assert coverage["status"] == coverage["base"]["status"] == status
    assert coverage["limitations"] == ["base-omissions"]


def test_deep_elif_is_indexed_once_and_retains_structural_clone(tmp_path):
    repo = tmp_path / "repo"
    text = "def test_deep(x):\n    if x == 0: pass\n" + "".join(
        f"    elif x == {n}: pass\n" for n in range(1, 266))
    base = init_git_repo(repo, {"tests/test_peer.py": text.replace("test_deep", "test_peer")})
    head = commit_files(repo, "deep test", {"tests/test_deep.py": text})
    report = build_compaction_index(repo, base, head)
    assert report["stats"]["skipped_python_files"] == 0 and not report["limitations"]
    hints = report["test_hygiene"]
    assert (hints["status"], hints["analyzed_paths"], hints["omitted_paths"]) == ("ok", 1, 0)
    assert hints["new_defs"] == hints["mega_test_defs"] == 1
    assert hints["pointers"]["new_defs"] == ["tests/test_deep.py:1"]
    cluster, = report["clone_clusters"]
    assert {item["path"] for item in cluster["occurrences"]} == {"tests/test_deep.py", "tests/test_peer.py"}


def test_mixed_python_newlines_preserve_definition_spans(tmp_path):
    repo = tmp_path / "repo"
    source = "def first():\r    if True:\n        pass\n    return 1\rdef second():\r    return 2\r\n"
    base = init_git_repo(repo, {"app.py": source})
    head = commit_files(repo, "edit second", {"app.py": source.replace("return 2", "return 3")})
    report = build_compaction_index(repo, base, head)
    assert not report["limitations"]
    assert [(s["name"], s["lineno"], s["diff_provenance"]) for s in report["symbols"]] == [
        ("first", 1, "preexisting_base"), ("second", 5, "modified_in_diff")]


def test_non_regular_test_paths_are_counted_without_reading_their_targets(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    target = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"model.py")
    for mode, oid, path in [("120000", target.decode().strip(), "tests/test_link.py"),
                            ("160000", base, "tests/test_submodule.py")]:
        subprocess.run(["git", "update-index", "--add", "--cacheinfo", mode, oid, path], cwd=repo, check=True)
    head = commit_files(repo, "links", {"app.py": "pass\n"})
    hints = build_compaction_index(repo, base, head)["test_hygiene"]
    assert (hints["status"], hints["analyzed_paths"], hints["omitted_paths"]) == ("unavailable", 0, 2)
    assert hints["limitations"] == ["non-regular"]


def test_blank_context_without_git_prefix_preserves_added_test_coordinates(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"test_api.py": "import pytest\n\ndef test_old(): pass\n"})
    subprocess.run(["git", "config", "diff.suppressBlankEmpty", "true"], cwd=repo, check=True)
    head = commit_files(repo, "insert", {"test_api.py": "import pytest\n\ndef test_new(): pass\ndef test_old(): pass\n"})
    hints = build_compaction_index(repo, base, head)["test_hygiene"]
    assert hints["pointers"]["missing_visible_assert"] == ["test_api.py:3"]


def test_binary_test_discloses_missing_hunks_without_losing_text_peers(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {".gitattributes": "test_binary.py -diff\n"})
    head = commit_files(repo, "mixed", {"test_binary.py": "def test_binary(): pass\n",
                                       "test_text.py": "def test_text(): pass\n"})
    hints = build_compaction_index(repo, base, head)["test_hygiene"]
    assert (hints["status"], hints["analyzed_paths"], hints["omitted_paths"]) == ("partial", 1, 1)
    assert hints["limitations"] == ["missing-text-hunks"]
    assert hints["pointers"]["new_defs"] == ["test_text.py:1"]


def test_non_python_diff_skips_repository_scan(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"broken.py": "if :"})
    head = commit_files(repo, "update", {"src/lib.rs": "", "src/tests.rs": ""})
    report = build_compaction_index(repo, base, head)
    assert report["language_scope"] == "python-only"
    assert (report["changed_python_files"], report["non_python_changed_files"]) == (0, 2)
    assert report["stats"]["python_files"] == 0 and not report["symbols"]
    assert "skipped repository scan" in report["limitations"][0]
    assert report["test_hygiene"]["skipped_non_python_test_paths"] == 1


def test_high_fan_in_counts_are_independent_of_path_samples(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {f"{root}/{i:02}.py": "obj.__init__()\n" * 2
                                for root in ("pkg", "tests") for i in range(45)})
    head = commit_files(repo, "add", {"core.py": "class C:\n    def __init__(self): return run()\n"})
    report = build_compaction_index(repo, base, head)
    entry = next(s for s in report["symbols"] if s["name"] == "__init__")
    assert (entry["caller_count"], entry["test_caller_count"], entry["external_caller_count"]) == (90, 45, 90)
    assert entry["classification"] == "live_external" and entry["callers_truncated"]
    assert report["shallow_wrappers"][0]["caller_count"] == 90
    cross, = report["cross_slice_callers"]
    warning, = report["dynamic_entrypoint_warnings"]
    assert len(entry["callers"]) + len(entry["test_callers"]) == len(cross["caller_files"]) == 3
    for paths in (entry["callers"], entry["test_callers"], cross["caller_files"]):
        assert paths and paths == sorted(paths)
    assert cross["callers_truncated"] and cross["external_caller_count"] == 90
    assert "callers" not in cross and "test_callers" not in cross
    assert not {"callers", "test_callers", "caller_files"}.intersection(warning)


@pytest.mark.parametrize("count", [3, 4])
def test_caller_samples_mark_only_omitted_paths(tmp_path, count):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"tests/test_api.py": "api.run()\n",
                                **{f"pkg/{i}.py": "api.run()\n" for i in range(count - 1)}})
    head = commit_files(repo, "api", {"api.py": "def run(): pass\n"})
    report = build_compaction_index(repo, base, head)
    entry, = report["symbols"]
    cross, = report["cross_slice_callers"]
    assert entry["caller_count"] == cross["external_caller_count"] == count
    assert entry["test_callers"] == ["tests/test_api.py"]
    assert len(entry["callers"]) + len(entry["test_callers"]) == len(cross["caller_files"]) == 3
    assert entry["callers_truncated"] == cross["callers_truncated"] == (count > 3)


def test_clone_preserves_nested_definition_and_literal_values():
    module = ast.parse("def outer():\n" + indent(_FUNCTION, "    ") + "    return accumulate\n")
    before = ast.dump(module, include_attributes=True)
    outer = module.body[0]
    assert isinstance(outer, ast.FunctionDef)
    assert compaction_scan.clone(outer)
    assert ast.dump(module, include_attributes=True) == before


class _BatchReader(GitMaterials):
    def __init__(self):
        self.batches = []
        self.blob = b"#" * (1024 * 1024)

    def read(self, *args, input_data=None, **kwargs):
        assert input_data is not None
        return b"1048576\n" * len(input_data.splitlines())

    def read_blobs(self, expected):
        self.batches.append(dict(expected))
        return {oid: self.blob for oid in expected}


def test_duplicate_blobs_keep_path_ownership_across_batches():
    reader = _BatchReader()
    files = {f"src/{i:02}.py": str(i % 3) * 40 for i in range(17)}
    sources = list(topology.sources(reader, files, {"src/16.py": "target"}))
    assert [path for path, _ in sources] == ["src/16.py", *sorted(files)[:-1]]
    assert [len(batch) for batch in reader.batches] == [3, 3, 1]
    assert all(blob is reader.blob for _, blob in sources)


def test_aggregate_limit_counts_duplicate_blob_per_python_path():
    reader = _BatchReader()
    files = {f"{i:03}.py": "a" * 40 for i in range(129)}
    sources = list(topology.sources(reader, files, {}))
    assert sources[-1] == ("128.py", "128 MiB total limit")
    assert len(reader.batches) == 16


def test_clone_scopes_include_unchanged_test_peers_once(tmp_path):
    repo = tmp_path / "repo"
    alternate = _FUNCTION.replace("total +=", "total -=")
    base = init_git_repo(repo, {"tests/old.py": _FUNCTION, "pkg/test_existing.py": alternate})
    head = commit_files(repo, "add peers", {"tests/new.py": _FUNCTION, "pkg/new.py": alternate})
    result = build_compaction_index(repo, base, head)
    clusters = result["clone_clusters"]
    assert len({item["sha256"] for item in clusters}) == len(clusters) == 2
    assert {item["scope"]: {occ["path"] for occ in item["occurrences"]} for item in clusters} == {
        "test_only": {"tests/old.py", "tests/new.py"}, "mixed": {"pkg/test_existing.py", "pkg/new.py"},
    }
    assert [item["path"] for item in result["dead_candidates"]] == ["pkg/new.py"]


def test_override_uses_module_runtime_guards(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    head = commit_files(repo, "methods", {"app.py": """from typing import TYPE_CHECKING, TYPE_CHECKING as tc
class Worker(External):
    def finish(self):
        if tc: super().finish()
    def literal(self):
        if TYPE_CHECKING: super().literal()
    def local(self):
        import typing as t
        if t.TYPE_CHECKING: super().local()
    def active(self):
        super().active()
"""})
    symbols = build_compaction_index(repo, base, head)["symbols"]
    assert {s["name"]: s["override_candidate"] for s in symbols if s["qualname"].startswith("Worker.")} == {
        "finish": False, "literal": False, "local": False, "active": True}


def test_runtime_reachability_provenance_and_overrides(tmp_path):
    repo = tmp_path / "repo"
    baseline = """def stable(): pass
def stranded(): return 1
def changed(): return 2
"""
    base = init_git_repo(repo, {
        "api.py": baseline,
        "client.py": "from api import stranded\nstranded()\n",
        "base.py": "class Base:\n    def execute(self): pass\nclass Middle(Base): pass\n",
        "tests/test_hooks.py": "api.install()\napi.ordinary()\n",
        "hooks.py": """getattr(api, 'install', None)
def load():
    mod = "pkg.plugin"
    group = "pkg.extension"
    importlib.import_module(mod)
    entry_points(group=group)
for key in ('activate', 'register'):
    getattr(api, key)()
fields: tuple[str, ...] = ('toggle',)
for name in fields:
    getattr(api, name)
[getattr(api, attr) for attr in ('dispatch_hook',)]
lookup = {'start': 'launch'}
getattr(api, lookup.get(key))
if api.boot() and TYPE_CHECKING:
    api.typed()
hasattr(api, 'feature')
setattr(api, 'tune', new)
delattr(api, 'drop')
monkeypatch.setattr(api, 'inspector', new)
if typing.TYPE_CHECKING:
    from api import typed
    getattr(api, 'typed')
else:
    api.production()
if TYPE_CHECKING and enabled:
    api.stable()
""",
    })
    head = commit_files(repo, "change hooks", {
        "api.py": baseline.replace("return 2", "return 3") + """def inspector(obj): return getattr(obj, 'field')
def install(): pass
def ordinary(): pass
def activate(): pass
def boot(): pass
def toggle(): pass
def dispatch_hook(): pass
def launch(): pass
def register(): pass
def feature(): pass
def drop(): pass
def tune(): pass
def typed(): pass
def production(): pass
def plugin(): pass
def extension(): pass
def pytest_configure(config): pass
class Child(Middle):
    def execute(self): pass
    def finalize(self): super().finalize()
    def forward(self): pass
    def visit_Call(self): pass
    def unused(self): pass
""",
        "client.py": "pass\n",
    })
    result = build_compaction_index(repo, base, head, limits={"max_files": 1})
    dead = {s["qualname"]: s["diff_provenance"] for s in result["dead_candidates"]}
    assert dead == {"stable": "preexisting_base", "stranded": "orphaned_by_diff", "changed": "modified_in_diff",
                    "inspector": "added_in_diff", "typed": "added_in_diff", "Child": "added_in_diff",
                    "Child.unused": "added_in_diff"}
    symbols = {s["qualname"]: s for s in result["symbols"]}
    assert symbols["production"]["classification"] == symbols["boot"]["classification"] == "live_external"
    assert symbols["ordinary"]["classification"] == "test_only_callers"
    assert symbols["install"]["classification"] == "dynamic_test_only"
    assert symbols["plugin"]["dynamic_reasons"] == ["import_module"]
    assert symbols["extension"]["dynamic_reasons"] == ["entry_points"]
    assert symbols["pytest_configure"]["classification"] == "dynamic_entrypoint"
    assert {result["symbols"][s["symbol_index"]]["name"] for s in result["dynamic_entrypoint_warnings"]
            if "getattr" in s["dynamic_reasons"]} == {
        "install", "activate", "register", "feature", "tune", "drop", "toggle", "dispatch_hook", "launch"}
    assert {s["name"] for s in result["symbols"] if s["override_candidate"]} == {
        "execute", "finalize", "forward", "visit_Call", "pytest_configure"}


def test_hygiene_uses_exact_test_hunks_beyond_packet_edit_and_path_limits(tmp_path):
    repo = tmp_path / "repo"
    old = "class Buffer: pass\ndef test_untouched():\n    assert not hasattr(api, 'old')\n"
    before = old + "def test_large(): pass\n"
    base = init_git_repo(repo, {"tests/test_a.py": before})
    new = """def test_large():
    def local():
        return 42
    patch('pkg._value')
    assert not hasattr(api, 'obsolete')
    with pytest.raises((TypeError, ValueError)):
        prepare()
        local()
        fail()
"""
    after = old + new + "    assert True\n" * 601
    packet = {"changes": [{"path": "tests/test_a.py", "status": "M",
                           "before": {"git_object": "old"}, "after": {"git_object": "new"}}],
              "source": {"blobs": {"old": {"text": before}, "new": {"text": after}}}}
    assert hygiene.analyze_packet(packet)["limitations"] == ["diff-edit-limit"]
    head = commit_files(repo, "test changes", {
        "tests/test_a.py": after,
        "tests/test_b.py": "class TestData: pass\nclass Buffer:\n    pass\n"
                           "def first():\n    class Fake: pass\ndef second():\n    class Fake: pass\n",
        **{f"tests/test_{n}.py": "class TestData: pass\n" for n in range(hygiene.MAX_TEST_PATHS)},
    })
    result = build_compaction_index(repo, base, head, limits={"max_files": 1})
    hints = result["test_hygiene"]
    assert hints["analyzed_paths"] == hygiene.MAX_TEST_PATHS + 2 and hints["omitted_paths"] == 0
    for key in ("mega_test_defs", "nested_helpers", "literal_private_patches", "not_hasattr",
                "bare_raises", "multi_statement_raises"):
        assert hints[key] == 1
        assert hints["pointers"][key][0].startswith("tests/test_a.py:")
    assert hints["nested_helper_loc"] == 2
    fake, = result["duplicate_test_fakes"]
    assert (fake["name"], fake["count"], fake["total_loc"]) == ("Buffer", 2, 3)
    assert [(item["path"], item["line"]) for item in fake["occurrences"]] == [
        ("tests/test_a.py", 1), ("tests/test_b.py", 2)]
    assert len({item["slice_id"] for item in fake["occurrences"]}) == 2


@pytest.mark.parametrize(("peer", "scope"), [("pkg", "prod"), ("tests", "mixed"), ("both", "test_only")])
def test_near_clones_merge_overlapping_windows_and_exclude_unchanged_files(tmp_path, peer, scope):
    repo = tmp_path / "repo"
    body = "def combine(x):\n" + "    x = (x + 10) * x\n" * 18 + "    return x\n"
    base = init_git_repo(repo, {"pkg/old.py": body})
    first = "tests" if peer == "both" else "pkg"
    second = "tests" if peer == "both" else peer
    head = commit_files(repo, "add similar blocks", {
        first + "/a.py": body, second + "/b.py": body.replace("combine", "scale").replace("x", "y").replace("10", "7"),
    })
    result = build_compaction_index(repo, base, head)
    longest = result["near_clone_clusters"][0]
    assert longest["scope"] == scope and longest["token_count"] > 140
    assert [(o["symbol"], o["start_line"], o["end_line"]) for o in longest["occurrences"]] == [
        ("combine", 1, 20), ("scale", 1, 20)]


def test_unchanged_config_with_large_integer_settings_is_indexed(tmp_path):
    repo = tmp_path / "repo"
    mask = "0x" + "f" * 4096
    base = init_git_repo(repo, {"configs/masks.py": f"MASK = {mask}\nOFFSET = -{mask}\n"})
    source = f"class Config:\n    MASK = +{mask}\n    OFFSET = -{mask[:-1]}0\ndef run(x={mask}): pass\n"
    head = commit_files(repo, "defaults", {"app.py": source})
    result = build_compaction_index(repo, base, head, out_dir=tmp_path / "out")
    interface = json.loads((tmp_path / "out" / "interface_index.json").read_bytes())
    assert {d["name"] for d in interface["declarations"]} == {"Config", "run"}
    assert result["stats"]["python_files"] == 2 and not result["limitations"]
    flags = result["new_config_flags"]
    assert {f["field_name"]: f["zero_config_activation"] for f in flags} == {"MASK": True, "OFFSET": False}
    assert all(0 < len(f["default"]) <= 120 for f in flags)


def test_config_comparisons_use_the_entire_literal_before_display_truncation(tmp_path):
    repo = tmp_path / "repo"
    prefix = "a" * 130
    base = init_git_repo(repo, {"recipes/run.py": f"Options(name='{prefix}2', label='{prefix}1')\n"})
    head = commit_files(repo, "defaults", {"app.py": f'class Options:\n    name = "{prefix}1"\n    label = "{prefix}1"\n'})
    flags = build_compaction_index(repo, base, head)["new_config_flags"]
    assert {f["field_name"]: f["zero_config_activation"] for f in flags} == {"name": False, "label": True}
    assert {f["default"] for f in flags} == {"'" + prefix[:119]}


def test_config_fields_distinguish_refs_from_non_default_settings(tmp_path):
    repo = tmp_path / "repo"
    old = "@dataclass(frozen=True)\nclass Params:\n    old: int = 4\n"
    base = init_git_repo(repo, {
        "src/params.py": old,
        "recipes/first.py": "Params(quiet=None, active=True)\nOptions(offset=-2, mode=Mode.ON)\n",
        "configs/x.py": "def make(options, silent=False): return Options(silent=silent, verbose=options['verbose'])\n",
        "src/main.py": "print(opts.quiet)\n",
        "tests/test_new.py": "Params(quiet=4)\n",
    })
    head = commit_files(repo, "options", {"src/params.py": old + """    quiet: int | None = None
    active: bool = False
class Options:
    silent = False
    verbose = False
    offset: int = -1
    mode: Mode = Mode.OFF
class Mapping(typing.TypedDict):
    extra: int
"""})
    flags = {f["field_name"]: f for f in build_compaction_index(repo, base, head)["new_config_flags"]}
    assert set(flags) == {"quiet", "active", "silent", "verbose", "extra", "offset", "mode"}
    assert {key for key, value in flags.items() if value["zero_config_activation"]} == {"quiet", "silent", "verbose", "extra"}
    assert flags["quiet"] == dict(path="src/params.py", line=4, class_name="Params", field_name="quiet",
                                  default="None", src_refs=1, config_refs=1, test_refs=1, zero_config_activation=True)


def test_generic_names_and_frequent_definitions_flag_cross_slice_and_wrapper_collisions(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"caller.py": "obj.forward(1)\nobj.shared(1)\n",
                                **{f"other/{i}.py": "def shared(): pass\n" for i in range(50)}})
    head = commit_files(repo, "wrappers", {"lib.py": "def forward(x): return send(x)\ndef shared(x): return send(x)\n"})
    result = build_compaction_index(repo, base, head)
    external = [result["symbols"][entry["symbol_index"]] for entry in result["cross_slice_callers"]]
    assert len(external) == len(result["shallow_wrappers"]) == 2
    assert all(item["generic_name_collision"] for item in external + result["shallow_wrappers"])


def test_near_clone_scope_includes_peers_beyond_display_limit(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    body = "def combine(x):\n" + "    x += 1\n" * 27
    head = commit_files(repo, "many peers", {**{f"pkg/p{i}.py": body for i in range(32)}, "tests/test_last.py": body})
    result = build_compaction_index(repo, base, head)
    cluster, = result["near_clone_clusters"]
    assert result["near_clones_truncated"] and len(cluster["occurrences"]) == 32
    assert cluster["scope"] == "mixed"


def test_tokenizer_keeps_source_warnings_out_of_audit_stderr():
    source = r"x = '\{'"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        filters = list(warnings.filters)
        stream = iter(compaction_signals._tokens(source))
        assert next(stream)[1:] == (1, 1)
        assert warnings.filters == filters
    assert not [w for w in caught if issubclass(w.category, SyntaxWarning)]


_PARALLEL_PROBE = """
import json, multiprocessing as mp, os, sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from ergora.review import compaction_scan, topology
from ergora.review.compaction_index import build_compaction_index
from ergora.storage.assets import canonical_json_bytes

repo, base, head, method, workers = sys.argv[1:]
submitted = []

class ObservedPool(ProcessPoolExecutor):
    def __init__(self, **kwargs):
        assert kwargs["mp_context"].get_start_method() == method
        assert kwargs["max_workers"] == int(workers)
        super().__init__(**kwargs)

    def submit(self, fn, item):
        submitted.append(item[0])
        return super().submit(fn, item)

os.cpu_count = lambda: int(workers)
topology.worker_context = lambda: mp.get_context(method)
compaction_scan.ProcessPoolExecutor = ObservedPool
report = build_compaction_index(Path(repo), base, head)
sys.stdout.buffer.write(json.dumps([hash("seed probe"), submitted]).encode() + b"\\n")
sys.stdout.buffer.write(canonical_json_bytes(report))
"""


def test_parallel_compaction_reduces_untouched_modules_in_git_order(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    files = {f"pkg/lib{i:03}.py": _FUNCTION.replace("accumulate", f"dispatch{i}") + "api.live()\n" * (i % 21)
             for i in range(260)}
    base = init_git_repo(repo, files | {
        "pkg/__init__.py": "from .changed import Config as Options\n",
        "recipes/default.py": 'from pkg import Options\nsettings = {"fea" "ture": True}\nOptions(fast=True)\n',
        "consumer.py": "ｇetattr(api, 'late')()\n",
        "pkg/alias.py": "from typing import TYPE_CHECKING as alias\nif alias: api.guarded()\n",
        "broken.py": "def invalid(\n",
        "large.py": "#" * (1024 * 1024 + 1),
    })
    head = commit_files(repo, "add targets", {
        "pkg/changed.py": _FUNCTION + '__all__ = ["exposed"]\nclass Config:\n    feature = False\n    fast = False\n'
                          "def live(): pass\ndef guarded(): pass\ndef late(): pass\ndef exposed(): pass\n",
        "other.py": "class Config:\n    fast = False\n",
        "tests/test_changed.py": "def test_changed(): api.live()\n",
    })
    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    report = build_compaction_index(repo, base, head)
    reference = canonical_json_bytes(report)
    inventory = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", base], cwd=repo, text=True)
    for method in sorted({"spawn", "forkserver"}.intersection(mp.get_all_start_methods())):
        hashes = set()
        for seed, workers in (("17", "2"), ("113", "8")):
            output = subprocess.check_output(
                [sys.executable, "-c", _PARALLEL_PROBE, str(repo), base, head, method, workers],
                env={**os.environ, "PYTHONPATH": str(IMPORT_ROOT), "PYTHONHASHSEED": seed}, timeout=60,
            )
            metadata, payload = output.split(b"\n", 1)
            fingerprint, submitted = json.loads(metadata)
            hashes.add(fingerprint)
            assert submitted == inventory.splitlines()
            assert payload == reference
        assert len(hashes) == 2
    symbols = {s["name"]: s for s in report["symbols"]}
    assert symbols["live"]["caller_count"] == sum(bool(i % 21) for i in range(260)) + 1
    assert symbols["exposed"]["dynamic_reasons"] == ["__all__"]
    assert symbols["late"]["dynamic_reasons"] == ["getattr"]
    assert symbols["guarded"]["classification"] == "dead_candidate"
    assert report["stats"]["skipped_python_files"] == 2
    assert {(f["path"], f["field_name"]): f["zero_config_activation"] for f in report["new_config_flags"]} == {
        ("pkg/changed.py", "feature"): False, ("pkg/changed.py", "fast"): False, ("other.py", "fast"): True,
    }
    cluster, = report["clone_clusters"]
    assert [item["path"] for item in cluster["occurrences"]] == ["pkg/changed.py", *sorted(files)]


def test_git_path_bytes_cannot_collide_with_literal_escapes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"readme.md": "base"})

    def stage(path, text):
        oid = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], input=text, cwd=repo).strip()
        subprocess.run(["git", "update-index", "--add", "-z", "--index-info"],
                       cwd=repo, input=b"100644 " + oid + b"\t" + path + b"\0", check=True)

    peer = _FUNCTION.encode() + b"api.live()\n"
    for name in (b"\xff.py", b"\\xff.py", b"z.py"):
        stage(name, peer)
    base = commit_files(repo, "add peers", {"readme.md": "peers"})
    owned = _FUNCTION.encode() + b"def live(): pass\n"
    stage(b"new-\xfe.py", owned)
    stage(b"new-z.py", _FUNCTION.encode())
    head = commit_files(repo, "add target", {"readme.md": "changed"})
    inventory = subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", head], cwd=repo).split(b"\0")
    assert [p for p in inventory if p.endswith(b".py")] == [
        b"\\xff.py", b"new-z.py", b"new-\xfe.py", b"z.py", b"\xff.py",
    ]
    ordered = ["new-z.py", r"new-\xfe.py", r"\\xff.py", "z.py", r"\xff.py"]
    report = build_compaction_index(repo, base, head)
    cluster, = report["clone_clusters"]
    assert [entry["path"] for entry in cluster["occurrences"]] == ordered
    item, = [s for s in report["symbols"] if s["name"] == "live"]
    assert item["path"] == r"new-\xfe.py"
    assert item["callers"] == ordered[2:]

    # Both owned files and exactly two untouched peers fit, charging duplicate OIDs per path.
    monkeypatch.setattr(topology, "MAX_PYTHON_BYTES", len(owned) + len(_FUNCTION.encode()) + 2 * len(peer))
    limited = build_compaction_index(repo, base, head)
    assert limited["coverage"]["omitted_examples"] == {"unavailable-source": [r"\xff.py"]}
    assert [entry["path"] for entry in limited["clone_clusters"][0]["occurrences"]] == ordered[:-1]
    live, = [s for s in limited["symbols"] if s["name"] == "live"]
    assert live["callers"] == ordered[2:-1]
    assert list(topology.repo_health(repo, head)["coverage"]["omitted_examples"].values()) == [[r"\xff.py"]]


def test_git_batches_preserve_omission_ordinals_and_both_limits():
    class Reader(_BatchReader):
        def read(self, *args, input_data=None, **kwargs):
            assert input_data is not None
            return b"".join(str(int(oid)).encode() + b"\n" for oid in input_data.splitlines())

        def read_blobs(self, expected):
            return {oid: b"#" * size for oid, size in expected.items()}

    sizes = [890_000] * 9 + [1_048_577, 800_000, *([0] * 250)]
    files = {f"{i:04}.py": str(size) for i, size in enumerate(sizes)}
    batches = list(topology.source_batches(Reader(), files, {}))
    assert [path for batch in batches for path, _ in batch] == list(files)
    assert batches[0][9][1] == "1 MiB file limit"
    assert all(len(batch) <= 128 and sum(len(b) for _, b in batch if isinstance(b, bytes)) <= 8 * 1024**2
               for batch in batches)


def test_provenance_matches_exact_multisets_before_roles_and_residual_source_order(tmp_path):
    repo = tmp_path / "repo"
    getter = "    @property\n    def size(self): return 1\n"
    setter = "    @size.setter\n    def size(self, value): self.value = value\n"
    delete = "    @size.deleter\n    def size(self): del self.value\n"
    overload = "@typing.overload\ndef fetch(x: int): ...\n"
    shared = "def shared(): return 7\n"
    base = init_git_repo(repo, {"api.py": "class Book:\n" + getter + setter + overload +
                                 "def fetch(x): return x\n" + shared * 2 + "def other(): return 1\ndef other(): return 2\n",
                                 "options.py": "class Config:\n    fast = True\nclass Config:\n    slow = True\n"})
    head = commit_files(repo, "edit repeated definitions", {
        "api.py": "class Book:\n" + getter + delete + setter.replace("= value", "= int(value)") +
                  overload.replace("int", "str") + overload + "def fetch(x): return x[0]\n" +
                  shared * 3 + "def other(): return 3\ndef other(): return 1\n",
        "options.py": "class Config:\n    fast = True\n    slow = False\nclass Config:\n    slow = True\n",
    })
    report = build_compaction_index(repo, base, head)
    expected = {
        "Book.size": ["preexisting_base", "added_in_diff", "modified_in_diff"],
        "fetch": ["added_in_diff", "preexisting_base", "modified_in_diff"],
        "shared": ["preexisting_base", "preexisting_base", "added_in_diff"],
        "other": ["modified_in_diff", "preexisting_base"],
        "Config": ["modified_in_diff", "preexisting_base"],
    }
    for name, order in expected.items():
        assert [s["diff_provenance"] for s in report["symbols"] if s["qualname"] == name] == order
    assert [(f["field_name"], f["line"]) for f in report["new_config_flags"]] == [("slow", 3)]


@pytest.mark.parametrize("separators", [("\r", "\n"), ("\n", "\r"), ("\r", "\r"), ("\r\n", "\r\n"), ("\n", "\n")])
def test_test_deletions_use_base_decorators_and_physical_line_spans(tmp_path, separators):
    repo = tmp_path / "repo"
    old = ("def test_untouched(): pass\n@mark\ndef test_marked(): pass\ndef test_sibling(): pass\n"
           "def test_removed(): pass\ndef test_same(): pass\ndef test_same():\n    run()\n    assert done\n")
    new = old.replace("@mark\n", "").replace("def test_removed(): pass\n", "").replace("    assert done\n", "")
    before = old.replace("\n", separators[0])
    after = new.replace("\n", separators[1])
    base = init_git_repo(repo, {"test_case.py": before})
    head = commit_files(repo, "delete mark, sibling and assertion", {"test_case.py": after})
    hints = build_compaction_index(repo, base, head)["test_hygiene"]
    packet = {"changes": [{"path": "test_case.py", "status": "M",
                           "before": {"git_object": "a"}, "after": {"git_object": "b"}}],
              "source": {"blobs": {"a": {"text": before}, "b": {"text": after}}}}
    for report in (hints, hygiene.analyze_packet(packet)):
        assert report["status"] == "ok" and report["new_defs"] == 0
        assert report["missing_visible_assert"] == 2
        assert report["pointers"]["missing_visible_assert"][0] == "test_case.py:2"


@pytest.mark.parametrize("mixed_newlines", [False, True], ids=["multibyte", "crlf-at-limit"])
def test_oversized_bare_cr_head_does_not_reread_base_for_line_diff(tmp_path, monkeypatch, mixed_newlines):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"test_case.py": "def test_case(): pass\r"})
    prior = subprocess.check_output(["git", "rev-parse", f"{base}:test_case.py"], cwd=repo, text=True).strip()
    if mixed_newlines:
        prefix = "def test_x(): pass\r#"
        source = prefix + "x" * (hygiene.MAX_FILE_BYTES - len(prefix) - 1) + "\r\n"
        assert len(source.encode()) == hygiene.MAX_FILE_BYTES + 1
        assert len(hygiene.normalize_newlines(source).encode()) == hygiene.MAX_FILE_BYTES
    else:
        source = "def test_case(): run()\r#" + "é" * (hygiene.MAX_FILE_BYTES // 2)
    head = commit_files(repo, "grow test above hygiene limit", {"test_case.py": source})
    reads = []
    read_blobs = GitMaterials.read_blobs

    def observe(reader, expected):
        reads.extend(expected)
        return read_blobs(reader, expected)

    monkeypatch.setattr(GitMaterials, "read_blobs", observe)
    report = build_compaction_index(repo, base, head)
    assert report["coverage"]["status"] == "ok"
    assert reads.count(prior) == 1  # Only the initial base definition scan.
    assert report["test_hygiene"]["skip_counts"] == {"file-too-large": 1}


def test_renamed_non_python_base_is_an_explicit_omission(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"sample.txt": "def test_case(): pass\n"})
    subprocess.run(["git", "mv", "sample.txt", "test_case.py"], cwd=repo, check=True)
    head = commit_files(repo, "rename", {"other.py": "pass\n"})
    result = build_compaction_index(repo, base, head)
    hints = result["test_hygiene"]
    assert (hints["analyzed_paths"], hints["omitted_paths"]) == (0, 1)
    assert hints["limitations"] == ["non-python-base"]


@pytest.mark.parametrize("insert", [False, True])
def test_identical_test_spans_prefer_the_surviving_occurrence(tmp_path, insert):
    repo = tmp_path / "repo"
    duplicate = "def test_repeat(): pass\n"
    single = "value = 1\n" + duplicate
    double = duplicate + single
    before, after = (single, double) if insert else (double, single)
    base = init_git_repo(repo, {"test_repeat.py": before})
    head = commit_files(repo, "change duplicate count", {"test_repeat.py": after})
    hints = build_compaction_index(repo, base, head)["test_hygiene"]
    analysis, error = hygiene.analyze_file(before, after, path="test_repeat.py", is_test=True)
    assert analysis and not error
    for result in (hints, analysis[2].counts):
        assert result["missing_visible_assert"] == result["new_defs"] == int(insert)


def test_framework_hooks_require_matching_direct_or_inherited_ancestry(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {
        "parents.py": "from torch.nn import Module as Layer\nclass Middle(Layer): pass\n",
        **{f"peers/{i}.py": "pass\n" for i in range(102)},
    })
    methods = "".join(f"    def {name}(self): pass\n"
                      for name in ("get_extra_state", "set_extra_state", "extra_repr", "setup_context", "reset_parameters"))
    file = "from torch import autograd as grad\nfrom unrelated import Module\n"
    classes = {"Block": "Middle", "Direct": "torch.nn.Module", "Op": "grad.Function",
               "Plain": "Other", "Foreign": "Module", "Bare": "object"}
    head = commit_files(repo, "add classes", {
        "impl.py": file + "".join(f"class {name}({parent}):\n{methods}" for name, parent in classes.items()),
    })
    entries = build_compaction_index(repo, base, head)["symbols"]
    hooks = {s["qualname"] for s in entries if s["override_candidate"]}
    assert hooks == {"Op.setup_context"} | {f"{cls}.{method}" for cls in ("Block", "Direct")
                                           for method in ("get_extra_state", "set_extra_state", "extra_repr")}


def test_explicit_config_constructor_settings_are_class_specific(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"recipes/run.py": "from cfg import FastOptions as Opt\nOpt(enable=True)\n"})
    head = commit_files(repo, "add flags", {
        "cfg.py": "class FastOptions:\n    enable = False\nclass SafeOptions:\n    enable = False\n",
        "proxy.py": "async def relay(x, **kw): return await remote(x, **kw)\n"
                    "async def transform(x): return await remote(x + 1)\n",
    })
    result = build_compaction_index(repo, base, head)
    assert {f["class_name"]: f["zero_config_activation"] for f in result["new_config_flags"]} == {
        "FastOptions": False, "SafeOptions": True,
    }
    wrapper, = result["shallow_wrappers"]
    assert (wrapper["wrapper"], wrapper["target"]) == ("relay", "remote")


_OPTIONS_CLASS = "from dataclasses import dataclass\n@dataclass\nclass {name}:\n    enable: bool = False\n"


@pytest.mark.parametrize("owned_export", [False, True])
@pytest.mark.parametrize("owned_recipe", [False, True])
def test_reexported_constructor_activates_only_the_defining_class(tmp_path, owned_export, owned_recipe):
    repo = tmp_path / "repo"
    before, after = {"README.md": "base\n"}, {}
    (after if owned_export else before)["pkg/__init__.py"] = "from .fast import FastOptions as Options\n"
    (after if owned_recipe else before)["recipes/run.py"] = "from pkg import Options as Opt\nOpt(enable=True)\n"
    base = init_git_repo(repo, before)
    head = commit_files(repo, "add options", {
        **after,
        "pkg/fast.py": _OPTIONS_CLASS.format(name="FastOptions"),
        "other.py": _OPTIONS_CLASS.format(name="Options"),
    })
    flags = build_compaction_index(repo, base, head)["new_config_flags"]
    assert {(f["class_name"], f["field_name"]): f["zero_config_activation"] for f in flags} == {
        ("FastOptions", "enable"): False, ("Options", "enable"): True,
    }


@pytest.mark.parametrize("owned", [False, True])
def test_local_constructor_keeps_its_identity_across_a_later_reexport(tmp_path, owned):
    repo = tmp_path / "repo"
    options = _OPTIONS_CLASS.format(name="Options")
    recipe = {"recipes/run.py": f"from other import Options\n{options}Options(enable=True)\nfrom other import Options\n"}
    base = init_git_repo(repo, None if owned else recipe)
    head = commit_files(repo, "add options", {"other.py": options, **(recipe if owned else {})})
    flags = build_compaction_index(repo, base, head)["new_config_flags"]
    expected = {"other.py": True}
    if owned:
        expected["recipes/run.py"] = False
    assert {f["path"]: f["zero_config_activation"] for f in flags} == expected


@pytest.mark.parametrize("owned", [False, True])
@pytest.mark.parametrize(("recipe", "active"), [
    ("from cfg import FastOptions as Opt\nOpt(enable=True)\nfrom cfg import SafeOptions as Opt\nOpt(enable=False)\n", True),
    ("def fast():\n    from cfg import FastOptions as Opt\n    return Opt(enable=True)\n"
     "def safe():\n    from cfg import SafeOptions as Opt\n    return Opt(enable=False)\n", True),
    ("from cfg import SafeOptions as Opt\nconfig.Opt(enable=True)\n", False),
    ("from cfg import FastOptions\nOpt = FastOptions\nOpt(enable=True)\n", True),
    ("from cfg import FastOptions as Fast\nAlias = Fast\nOpt: type = Alias\nOpt(enable=True)\n", True),
    ("from cfg import FastOptions as Opt\nOpt = Opt(enable=True)\n", True),
    ("from cfg import FastOptions as Opt\nOpt = other\nOpt(enable=True)\n", False),
    ("from cfg import FastOptions\nOpt = FastOptions\nOpt = factory()\nOpt(enable=True)\n", False),
    ("from cfg import FastOptions as Opt\nclass Opt: pass\nOpt(enable=True)\n", False),
    ("from cfg import FastOptions as Opt\ndef Opt(**kwargs): pass\nOpt(enable=True)\n", False),
    ("from cfg import FastOptions as Opt\nimport other as Opt\nOpt(enable=True)\n", False),
    ("from cfg import FastOptions as Opt\ndef inner(Opt): Opt(enable=True)\n", False),
    ("from cfg import FastOptions as Opt\ndef inner():\n    Opt = SafeOptions\nOpt(enable=True)\n", True),
    ("from cfg import FastOptions as Opt\ndef make(Opt=Opt(enable=True)): return Opt\n", True),
    ("from cfg import FastOptions as Opt\n@Opt(enable=True)\ndef make():\n    Opt = SafeOptions\n", True),
    ("from cfg import FastOptions as Opt\nclass Bound:\n    Opt = SafeOptions\n"
     "    def make(self): return Opt(enable=True)\n", True),
    ("from cfg import FastOptions as Opt\nitems = [Opt(enable=True) for Opt in factories]\n", False),
    ("from cfg import FastOptions as Opt\nitems = [Opt() for Opt in factories]\nOpt(enable=True)\n", True),
    ("from cfg import FastOptions as Opt\nif Opt(enable=True) and TYPE_CHECKING:\n    SafeOptions(enable=True)\n", True),
])
def test_config_constructor_aliases_follow_scope_and_order(tmp_path, owned, recipe, active):
    repo = tmp_path / "repo"
    recipes = {"recipes/run.py": recipe}
    base = init_git_repo(repo, None if owned else recipes)
    head = commit_files(repo, "add options", {
        "cfg.py": "class FastOptions:\n    enable = False\nclass SafeOptions:\n    enable = False\n",
        **(recipes if owned else {}),
    })
    flags = build_compaction_index(repo, base, head)["new_config_flags"]
    assert {f["class_name"]: f["zero_config_activation"] for f in flags} == {
        "FastOptions": not active, "SafeOptions": True,
    }


def test_shared_name_keeps_self_recursion_and_external_samples_definition_specific(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"tests/test_use.py": "api.dispatch()\n", "outside.py": "api.dispatch()\n"})
    head = commit_files(repo, "add same-name definitions", {
        "a.py": "def dispatch(): return dispatch()\n",
        "b.py": "def dispatch(): pass\ndispatch()\n",
        "c.py": "def dispatch(): pass\n",
    })
    report = build_compaction_index(repo, base, head, limits={"max_files": 1})
    callers = {s["path"]: s for s in report["symbols"]}
    assert callers["a.py"]["callers"] == ["b.py", "outside.py"]
    assert callers["b.py"]["callers"] == callers["c.py"]["callers"] == ["a.py", "b.py"]
    assert {p: row["caller_count"] for p, row in callers.items()} == {"a.py": 3, "b.py": 4, "c.py": 4}
    assert {p: row["external_caller_count"] for p, row in callers.items()} == {"a.py": 3, "b.py": 3, "c.py": 4}
    for cross in report["cross_slice_callers"]:
        item = report["symbols"][cross["symbol_index"]]
        assert item["test_callers"] == ["tests/test_use.py"]
        assert item["path"] not in cross["caller_files"]
        assert cross["callers_truncated"] == (item["path"] == "c.py")


def test_framework_hook_bindings_follow_header_order_and_distinguish_relative_imports(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"pkg/parent.py": "import torch.nn.modules as nn\nclass Middle(nn.Module): pass\n"})
    head = commit_files(repo, "add subclasses", {"pkg/block.py": """from torch.nn.modules import Module as Layer
from .parent import Middle as Parent
class First(Layer):
    def get_extra_state(self): pass
class Inherited(Parent):
    def set_extra_state(self, state): pass
Alias = Layer
from unrelated import Module as Layer
class Later(Layer):
    def extra_repr(self): pass
class Reused(Alias):
    def extra_repr(self): pass
from .torch.autograd import Function
class Relative(Function):
    def setup_context(ctx, inputs, output): pass
"""})
    entries = build_compaction_index(repo, base, head)["symbols"]
    assert {s["qualname"] for s in entries if s["override_candidate"]} == {
        "First.get_extra_state", "Inherited.set_extra_state", "Reused.extra_repr",
    }


@pytest.mark.parametrize("owned", [False, True])
def test_imported_parent_with_same_class_name_does_not_inherit_child_methods(tmp_path, owned):
    repo = tmp_path / "repo"
    parents = {
        "src/pkg/parent.py": "class Layer(torch.nn.Module):\n    def update(self): pass\n",
        "src/pkg/unrelated.py": "class Layer:\n    def fresh(self): pass\n",
        "src/pkg/__init__.py": "from .parent import Layer as BaseLayer\n",
        "src/pkg/public.py": "from . import BaseLayer\n",
    }
    base = init_git_repo(repo, None if owned else parents)
    methods = ("    def update(self): pass\n    def fresh(self): pass\n"
               "    def extra_repr(self): pass\n    def only_here(self): pass\n")
    head = commit_files(repo, "subclass a namesake via its alias", {
        **(parents if owned else {}),
        "src/pkg/layer.py": "from pkg.parent import Layer as Parent\nclass Layer(Parent):\n" + methods,
        "src/pkg/other.py": "from .unrelated import Layer as Base\nclass Layer(Base):\n" + methods,
        "src/pkg/public_child.py": "from pkg.public import BaseLayer\nclass Special(BaseLayer):\n" + methods,
    })
    symbols = build_compaction_index(repo, base, head)["symbols"]
    assert {(s["path"], s["name"]) for s in symbols if s["override_candidate"]} == {
        ("src/pkg/layer.py", "update"), ("src/pkg/layer.py", "extra_repr"), ("src/pkg/other.py", "fresh"),
        ("src/pkg/public_child.py", "update"), ("src/pkg/public_child.py", "extra_repr"),
    }


@pytest.mark.parametrize("owned", [False, True])
def test_reexported_module_prefix_preserves_suffix_and_ancestry(tmp_path, owned):
    repo = tmp_path / "repo"
    parents = {
        "base.py": "class Base:\n    def external(self): pass\n",
        "pkg/base.py": "class Base(torch.nn.Module):\n    def render(self): pass\n",
        "pkg/__init__.py": "from . import base as api\nfrom .loop import more as loop\n",
        "pkg/public.py": ("from . import api as exported\nimport base as parent\nimport torch as framework\n"
                          "import base\nbase = object()\n"),
    }
    base = init_git_repo(repo, None if owned else parents)
    head = commit_files(repo, "use re-exported modules", {
        **(parents if owned else {}),
        "child.py": """from pkg import api, loop
from pkg.public import exported, parent, framework, base as hidden
class Direct(api.Base):
    def extra_repr(self): pass
class Indirect(exported.Base):
    def render(self): pass
    def extra_repr(self): pass
class Absolute(parent.Base):
    def external(self): pass
    def render(self): pass
class Framework(framework.nn.Module):
    def extra_repr(self): pass
class Shadowed(hidden.Base):
    def external(self): pass
class Unrelated(api.Missing):
    def render(self): pass
class Cycle(loop.Missing):
    def extra_repr(self): pass
""",
    })
    symbols = build_compaction_index(repo, base, head)["symbols"]
    assert {s["qualname"] for s in symbols if s["override_candidate"]} == {
        "Direct.extra_repr", "Indirect.render", "Indirect.extra_repr", "Absolute.external", "Framework.extra_repr",
    }


@pytest.mark.parametrize("owned", [False, True])
def test_nested_parent_qualnames_distinguish_namesakes(tmp_path, owned):
    repo = tmp_path / "repo"
    parents = {"Outer.py": "class Base: pass\n", "pkg/base.py": """class Outer:
    class Base:
        def render(self): pass
    class Derived(Base): pass
class Other:
    class Base:
        def unrelated(self): pass
"""}
    base = init_git_repo(repo, None if owned else parents)
    child = """class Child(Outer.Base):
    def render(self): pass
    def unrelated(self): pass
"""
    files = {"other.py": "from Outer import Base\nclass Standalone(Base):\n    def render(self): pass\n"}
    child += "class Indirect(Outer.Derived):\n    def render(self): pass\n"
    if owned:
        files.update(parents)
        files["pkg/base.py"] += child
    else:
        files["child.py"] = "from pkg.base import Outer\n" + child
    head = commit_files(repo, "use nested bases", files)
    symbols = build_compaction_index(repo, base, head)["symbols"]
    assert {s["qualname"] for s in symbols if s["override_candidate"]} == {"Child.render", "Indirect.render"}
