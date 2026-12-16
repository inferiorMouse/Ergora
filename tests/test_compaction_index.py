"""Whole-head caller evidence, normalized clones and atomic review publication."""

import ast
import hashlib
import json
from pathlib import Path
from textwrap import indent

import pytest
from fixtures.git_support import commit_files, init_git_repo

from ergora.development.review import compaction_index
from ergora.development.review.compaction_index import build_compaction_index
from ergora.interfaces import cli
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
    external = {entry["qualname"]: entry["caller_files"] for entry in result["cross_slice_callers"]}
    assert external["existing"] == ["consumer/main.py"]
    assert external["forward"] == external["Client.fetch"] == ["pkg/use.py"]
    assert "helper" not in external
    warnings = {s["qualname"]: s["dynamic_reasons"] for s in result["dynamic_entrypoint_warnings"]}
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
    args = ["run", "review", "compaction-index", "--repo", str(repo), "--base", base[:12], "--head", head[:12],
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


@pytest.mark.parametrize("source", ["def broken(:", "#" * (1024 * 1024 + 1)], ids=["syntax", "oversize"])
def test_incomplete_head_does_not_publish_dead_candidates(tmp_path, source):
    repo = tmp_path / "repo"
    base = init_git_repo(repo, {"untouched.py": source})
    head = commit_files(repo, "add", {"api.py": "def maybe_live(): pass\n"})
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="untouched.py"):
        build_compaction_index(repo, base, head, out_dir=out)
    assert not out.exists()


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
    sources = list(compaction_index._sources(reader, files, {"src/16.py": "target"}))
    assert [path for path, _ in sources] == ["src/16.py", *sorted(files)[:-1]]
    assert [len(batch) for batch in reader.batches] == [3, 3, 1]
    assert all(blob is reader.blob for _, blob in sources)


def test_aggregate_limit_counts_duplicate_blob_per_python_path():
    reader = _BatchReader()
    files = {f"{i:03}.py": "a" * 40 for i in range(129)}
    with pytest.raises(ValueError, match=r"128.py: .*128 MiB total"):
        list(compaction_index._sources(reader, files, {}))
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
