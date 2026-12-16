"""Git-backed milestone audits and coverage shared with diff advisories."""

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime

import pytest
from fixtures.git_support import commit_files, init_git_repo

from ergora.development.review import hotspots, hygiene, topology
from ergora.development.review.compaction_index import build_compaction_index
from ergora.interfaces import cli


def test_runtime_components_keep_concrete_witnesses_and_type_only_edges_separate(tmp_path):
    repo = tmp_path / "repo"
    head = init_git_repo(repo, {
        "src/one/__init__.py": "",
        "src/one/a.py": "from two import b\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import three.c\n",
        "src/two/b.py": "def run():\n    import one.a\n",
        "src/three/c.py": "import one.a\n",
        "src/one/helper.py": "from . import a\n",
        "src/cli/__main__.py": "import three.c\n",
        "readme.md": "Material",
    })
    (repo / "src/one/a.py").write_text("this is invalid !")
    (repo / "extra.py").write_text("import two.b")
    data = topology.repo_health(repo, head[:12])
    assert (data["schema_version"], data["authority_effect"], data["scope"]) == (1, "none", "whole-repo")
    assert data["revision"] == head and data["counts"]["files"] == 7
    assert data["language_breakdown"][1]["docs"] == 1
    assert data == topology.repo_health(repo) and "churn_hotspots" not in data
    assert {"source": "src/one/a.py", "target": "src/three/c.py", "scope": "type_checking", "line": 4} in data["dependency_edges"]
    assert any(e["target"] == "src/one/a.py" and e["source"] == "src/one/helper.py" for e in data["dependency_edges"])
    for section, members in [("module", ["src/one/a.py", "src/two/b.py"]),
                             ("directory", ["src/one", "src/two"]), ("package", ["one", "two"])]:
        group, = data["dependency_components"][section]
        assert group["members"] == members and group["edge_count"] == 2
        assert group["witness_edges"] == [
            {"source": "src/one/a.py", "target": "src/two/b.py", "scope": "top_level", "line": 1},
            {"source": "src/two/b.py", "target": "src/one/a.py", "scope": "lazy", "line": 2},
        ]
    assert (repo / "src/one/a.py").read_text() == "this is invalid !"


def test_directory_projection_crosses_unchanged_modules_without_module_cycle(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"pkg/api.py": "from .inner import work", "pkg/inner/work.py": "from .. import base",
                         "pkg/base.py": "value = 3", "pkg/inner/readme.md": "Text"})
    data = topology.repo_health(repo)
    groups = data["dependency_components"]
    assert groups["module"] == groups["package"] == []
    assert groups["directory"][0]["members"] == ["pkg", "pkg/inner"]
    root = next(row for row in data["directories"] if row["path"] == "pkg")
    assert root == dict(path="pkg", direct_files=2, direct_python_modules=2, recursive_files=4,
                        python_sloc=2, fan_in=1, fan_out=1)


def test_shape_thresholds_and_cross_file_packing_are_advisory(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "pkg/__init__.py": "",
        "pkg/relay.py": "from .impl import run\ndef relay(x): return run(x)\n",
        "pkg/impl.py": """from typing import NamedTuple
class Row(NamedTuple):
    a: int
    b: int
    c: int
def unpack(row: Row):
    a, b, c = row
def plain(value: tuple[int, str, bytes]): pass
def ignore(pair: tuple[int, int], many: tuple[str, ...]): pass
def run(x: tuple[int, int, int]):
    a, b, c = x
    if a and b:
        return c
""" + "value = 0\n" * 600,
        "use.py": "from pkg.impl import run as consume\nfrom pkg import relay\nconsume((1, 2, 3))\n",
        "middle.py": "x = 1\n" * 35,
        "upper.py": "x = 1\n" * 600,
    })
    data = topology.repo_health(repo)
    micro = {item["path"]: item for item in data["micro_modules"]}
    assert set(micro) == {"use.py", "pkg/relay.py"}
    assert micro["pkg/relay.py"] == dict(path="pkg/relay.py", sloc=2, fan_in=1, fan_out=1,
                                        importer_dirs=["."], imported_dirs=["pkg"], forwarding_only=True)
    large, = data["large_modules"]
    assert large["path"] == "pkg/impl.py" and large["max_branch_count"] == 2 and large["fan_in"] == 2
    bundles = data["parameter_bundles"]
    assert [r["param"] for r in bundles] == ["x", "row", "value"]
    assert bundles[0]["caller_pack"] == "use.py:3" and bundles[0]["unpack_line"] == 11
    assert bundles[0]["tuple_length"] == 3 and bundles[1]["named_tuple"] == "Row"
    assert bundles[1]["tuple_length"] is None and bundles[2]["unpack_line"] is None


def test_scatter_recognizes_aliases_and_counts_distinct_sources(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "a.py": """import ast as syntax
from urllib.request import urlopen as get
syntax.parse(text)
syntax.parse(more)
get(url)
argv = [sys.executable, "-I", "-c", script]
db.execute("select * from records where id GLOB ?", params)
""",
        "b.py": "from ast import parse\nparse(text)\nargv = ['cc', '-I', 'include']\n",
    })
    scatter = topology.repo_health(repo)["primitive_scatter"]
    assert scatter["ast_parse"] == dict(distinct_files=2, occurrences=3, sites=["a.py:3", "b.py:2"], truncated=False)
    assert scatter["http_outbound"]["sites"] == ["a.py:5"]
    assert scatter["python_isolated_subprocess"]["sites"] == ["a.py:6"]
    assert scatter["sql_glob_query"]["sites"] == ["a.py:7"]


def test_churn_is_commit_relative_and_replayable_with_shallow_disclosure(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00Z")
    init_git_repo(repo, {"code.py": "a = 1", "early.rs": "fn main() {}"})
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-03T00:00:00Z")
    commit_files(repo, "boundary", {"code.py": "b = 2", "other.rs": "abc"})
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-04T00:00:00Z")
    revision = commit_files(repo, "anchor", {"code.py": "def f(a, b):\n    if a or b: return b\n"})
    commit_files(repo, "later", {"code.py": "new = 1"})
    args = ["run", "review", "repo-health", "--repo", str(repo), "--rev", revision, "--json", "--churn-days", "1"]
    assert cli.main(args) == 0
    first = capsys.readouterr().out
    assert cli.main(args) == 0
    second = capsys.readouterr().out
    assert hashlib.sha256(first.encode()).digest() == hashlib.sha256(second.encode()).digest()
    data = json.loads(first)
    assert data["coverage"]["churn"]["anchor_timestamp"] == datetime(2001, 1, 4, tzinfo=UTC).timestamp()
    python, other = data["churn_hotspots"]
    assert (python["touches"], python["complexity"], python["priority"], python["sloc"]) == (2, 3, 6, 2)
    assert other == dict(path="other.rs", touches=1, bytes=3)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth=1", repo.as_uri(), str(clone)], check=True)
    coverage = topology.repo_health(clone, churn_days=4)["coverage"]
    assert coverage["churn"]["status"] == "partial"
    assert any("shallow" in reason.lower() for reason in coverage["limitations"])
    with pytest.raises(ValueError, match="positive"):
        topology.repo_health(repo, churn_days=0)


def test_summary_preserves_totals_and_binds_details_without_overwriting(tmp_path, capsys):
    repo, out = tmp_path / "repo", tmp_path / "out"
    # Exact membership of this cycle alone exceeds the summary budget.
    names = [f"module_{i}_" + "a" * 100 for i in range(650)]
    files = {f"pkg/{name}.py": f"import ast\nast.parse(text)\nfrom . import {names[i-1]}\n"
             for i, name in enumerate(names)}
    init_git_repo(repo, {"settings.toml": "enabled = true"})
    for start in range(0, len(names), 100):
        commit_files(repo, "add peers", dict(list(files.items())[start:start + 100]))
    args = ["run", "review", "repo-health", "--repo", str(repo), "--out", str(out), "--json"]
    assert cli.main(args) == 0
    raw = (out / "repo-health.json").read_bytes()
    assert raw == capsys.readouterr().out.encode() and len(raw) <= 65536
    data = json.loads(raw)
    assert data["truncated"] and data["coverage"]["status"] == "ok"
    assert data["language_breakdown"][1]["config"] == 1
    assert 0 < len(data["micro_modules"]) < data["counts"]["micro_modules"] == 650
    assert data["counts"]["dependency_components"]["module"] == 1
    assert data["dependency_components"]["module"] == []
    assert data["primitive_scatter"]["ast_parse"]["distinct_files"] == 650
    detail = (out / "details.json").read_bytes()
    assert data["details"]["sha256"] == hashlib.sha256(detail).hexdigest()
    full = json.loads(detail)
    assert len(full["micro_modules"]) == 650
    assert full["dependency_components"]["module"][0]["members"] == sorted(files)
    assert cli.main(args) == 2 and (out / "repo-health.json").read_bytes() == raw


@pytest.mark.parametrize(("files", "status"), [
    ({"README.md": "docs"}, "not-applicable"),
    ({"src/lib.rs": "#[cfg(test)] mod tests {}"}, "not-applicable"),
    ({"tests/test_bad.py": "if :"}, "error"),
    ({"test_big.py": " " * (1024 * 1024 + 1)}, "unavailable"),
    ({"deep.py": "x = " + "1+" * 300 + "1"}, "unavailable"),
    ({"mod.py": "x = 1", "bad.py": "x\x00"}, "partial"),
    ({"mod.py": "value = '\\d'"}, "ok"),
], ids=["docs", "inline", "syntax", "oversize", "depth", "binary", "warning"])
def test_python_coverage_of_revision(tmp_path, files, status):
    repo = tmp_path / "repo"
    init_git_repo(repo, files)
    coverage = topology.repo_health(repo)["coverage"]
    assert coverage["status"] == status and coverage["language_scope"] == "python-only"
    assert coverage["analyzed_paths"] + coverage["omitted_paths"] == coverage["eligible_paths"]
    assert bool(coverage["limitations"]) == bool(coverage["omitted_paths"])


@pytest.mark.parametrize(("files", "status", "code", "unsupported"), [
    ({"guide.md": "docs"}, "not-applicable", 0, 0),
    ({"src/lib.rs": "#[cfg(test)] mod tests {}", "src/core.cpp": ""}, "not-applicable", 2, 0),
    ({"src/lib_test.rs": ""}, "unavailable", 1, 1),
    ({"tests/test_core.py": "def test_x(): pass", "src/tests.rs": ""}, "partial", 1, 1),
    ({"tests/test_core.py": "def test_x(): pass"}, "ok", 0, 0),
    ({"tests/test_core.py": "if :"}, "error", 0, 0),
])
def test_hygiene_contract_across_packet_hotspots_and_compaction(tmp_path, files, status, code, unsupported):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    head = commit_files(repo, "change", files)
    packet = dict(changes=[dict(path=p, status="A", before=None, after=dict(mode="100644", git_object=p)) for p in files],
                  source=dict(blobs={p: dict(text=text) for p, text in files.items()}))
    hints = hygiene.analyze_packet(packet)
    assert hints == hotspots.analyze_review_packet(packet)["test_hygiene"]
    index = build_compaction_index(repo, base, head)
    for row in (hints, index["test_hygiene"]):
        assert row["status"] == status and row["language_scope"] == "python-only"
        assert row["non_python_code_paths"] == code and row["skipped_non_python_test_paths"] == unsupported
        assert row["eligible_paths"] == row["analyzed_paths"] + row["omitted_paths"]
        assert (row["analyzed_paths"] > 0) == (status in {"partial", "ok"})


def test_bound_method_pack_uses_receiver_offset_and_qualified_symbol(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"example.py": """
class Runner:
    def use(self): return self.apply((1, 2, 3))
    def apply(self, row):
        a, b, c = row
        return a
class Peer:
    def apply(self, row):
        a, b, c = row
        return b
""" + "text = " + repr("SELECT " * 5000 + "globbing")})
    result = topology.repo_health(repo)
    first, second = result["parameter_bundles"]
    assert first["qualified_symbol"] == "Runner.apply" and first["caller_pack"] == "example.py:3"
    assert second["qualified_symbol"] == "Peer.apply" and second["caller_pack"] is None
    assert result["primitive_scatter"]["sql_glob_query"]["occurrences"] == 0


def test_compaction_discloses_invalid_material_on_either_endpoint(tmp_path):
    repo = tmp_path / "repo"
    before = init_git_repo(repo, {"test_a.py": "if :"})
    after = commit_files(repo, "fix", {"test_a.py": "def test_ok(): assert True"})
    (repo / "test_a.py").write_bytes(bytes([255]))
    subprocess.run(["git", "add", "test_a.py"], cwd=repo, check=True)
    bad = commit_files(repo, "invalid", {"other.py": ""})
    for start, end, reason in [(before, after, "syntax-error"), (after, bad, "invalid-source")]:
        hints = build_compaction_index(repo, start, end)["test_hygiene"]
        assert hints["status"] == "error" and hints["limitations"] == [reason]
        assert hints["analyzed_paths"] == 0 and hints["omitted_paths"] == 1


@pytest.mark.skipif(os.name != "posix", reason="Raw non-UTF-8 Git paths require a byte-oriented filesystem")
def test_inventory_and_history_keep_escaped_path_and_raw_byte_distinct(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {os.fsdecode(bytes([255]) + b".py"): "x = 1", r"\xff.py": "y = 2"})
    data = topology.repo_health(repo, churn_days=1)
    assert data["counts"]["files"] == data["coverage"]["analyzed_paths"] == 2
    assert {item["path"] for item in data["churn_hotspots"]} == {r"\xff.py", r"\\xff.py"}
