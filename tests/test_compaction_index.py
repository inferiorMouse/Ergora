"""Whole-head caller evidence, normalized clones and atomic review publication."""

import ast
import hashlib
import json
import subprocess
import warnings
from pathlib import Path
from textwrap import indent

import pytest
from fixtures.git_support import commit_files, init_git_repo

from ergora.interfaces import cli
from ergora.review import compaction_index, compaction_signals, hygiene, topology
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
    assert compaction_index._clone(outer)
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
        **{f"tests/test_{n}.py": "class TestData: pass\n" for n in range(20)},
    })
    result = build_compaction_index(repo, base, head, limits={"max_files": 1})
    hints = result["test_hygiene"]
    assert hints["analyzed_paths"] == 22 and hints["omitted_paths"] == 0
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
