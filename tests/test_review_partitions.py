"""Independent Git tree, digest, and coverage checks for offline review plans."""

import hashlib
import json
import os
import sys
from collections import Counter

import pytest
from fixtures.review_support import make_packet_source
from fixtures.review_support import packet_commit as commit
from fixtures.review_support import packet_git as git
from jsonschema import Draft202012Validator

from ergora._paths import DATA_ROOT
from ergora.autopilot.policy import slice_metrics
from ergora.autopilot.workspace.git import identity as ws_identity
from ergora.interfaces import cli
from ergora.review import hygiene, packets, partitions, topology
from ergora.review.compaction_index import build_compaction_index
from ergora.storage.git import GitChange, GitMaterials, resolve_numstat


def _repository(tmp_path, fmt="sha1"):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", f"--object-format={fmt}")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "config", "user.name", "Example")
    git(repo, "config", "user.email", "example@example.invalid")
    return repo


def _snapshot(repo, files):
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            path.unlink()
        else:
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
    git(repo, "add", "-A")
    return commit(repo, "snapshot")


def _plan(repo, base, head, destination, **kwargs):
    selection = partitions.ReviewRange("project", base, head, kwargs.pop("comparison", "merge-base"))
    receipt = partitions.plan(repo, selection, destination=destination, **kwargs)
    data = json.loads((destination / "plan.json").read_bytes())
    assert receipt["inventory_sha256"] == data["inventory_sha256"]
    assert receipt["coverage"] == data["coverage"]
    assert data["unassigned_changes"] == data["duplicate_primary_changes"] == []
    primary = [cid for group in data["slices"] for cid in group["primary_change_ids"]]
    assert len(set(primary)) == len(primary) == len(data["changes"])
    assert Counter(primary) == Counter(c["change_id"] for c in data["changes"])
    return data


def _group_paths(data):
    names = {c["change_id"]: c["new_path"] or c["old_path"] for c in data["changes"]}
    return [{names[cid] for cid in group["primary_change_ids"]} for group in data["slices"]]


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
@pytest.mark.parametrize("name", ["weird 名.md", pytest.param("weird \t名.md", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="Tabs are not portable filenames"))])
def test_plan_reproduces_candidate_tree_and_binds_sorted_inventory(tmp_path, fmt, name):
    repo = _repository(tmp_path, fmt)
    body = "".join(f"value_{i} = {i}\n" for i in range(40))
    base = _snapshot(repo, {"a.py": body, "b.py": "pure\n", "c.py": "gone\n", "d.sh": "echo ok\n"})
    git(repo, "update-index", "--chmod=+x", "d.sh")
    git(repo, "config", "core.filemode", "false")
    head = _snapshot(repo, {"a.py": None, "b.py": None, "c.py": None, "modified.py": body + "extra = 1\n",
                            "new.py": "pure\n", name: "docs\n", "image.bin": b"x\x00y",
                            "generated/keys.py": "A = 1\n", "tests/test_app.py": "def test_app(): pass\n"})
    dest = tmp_path / "result"
    data = _plan(repo, base, head, dest, emit_slices=True, max_files=2)
    assert data["object_format"] == fmt
    Draft202012Validator(json.loads((DATA_ROOT / "schemas/review-plan.json").read_bytes())).validate(data)
    changes = {c["new_path"] or c["old_path"]: c for c in data["changes"]}
    expected = {"modified.py": "prod_code", "new.py": "rename_only", "c.py": "prod_code", "d.sh": "prod_code",
                name: "docs_config", "image.bin": "binary", "generated/keys.py": "generated_or_lock",
                "tests/test_app.py": "test"}
    assert {p: c["category"] for p, c in changes.items()} == expected
    assert changes["c.py"]["new_path"] is None and changes["image.bin"]["added"] is None
    assert changes["new.py"]["old_path"] == "b.py" and changes["modified.py"]["old_path"] == "a.py"
    assert changes["d.sh"]["after_mode"] == "100755"
    keys = ("schema_version", "repository_id", "object_format", "base", "diff_base", "head",
            "comparison", "classification_policy", "changes")
    canonical = json.dumps({k: data[k] for k in keys}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert hashlib.sha256(canonical.encode()).hexdigest() == data["inventory_sha256"]
    git(repo, "read-tree", base)
    for group in data["slices"]:
        prefix = dest / "slices" / group["id"]
        payload = prefix.with_suffix(".patch").read_bytes()
        metadata = json.loads(prefix.with_suffix(".json").read_bytes())
        assert metadata["inventory_sha256"] == data["inventory_sha256"] and "changed_sources" not in metadata
        assert hashlib.sha256(payload).hexdigest() == metadata["patch_sha256"] == group["patch_sha256"]
        assert len(payload) == group["totals"]["diff_bytes"]
        git(repo, "apply", "--cached", input=payload)
    assert git(repo, "write-tree") == git(repo, "rev-parse", head + "^{tree}")


@pytest.mark.parametrize("pattern", ["*.json", "*"])
def test_plan_and_slice_metrics_classify_committed_text_tests_and_links(tmp_path, pattern):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {".gitattributes": f"{pattern} -diff\n", "ruff.schema.json": "old\nunchanged\n",
                            "gone.json": "a\nb", "was-binary.json": b"\0", "before.json": "same"})
    (repo / "before.json").rename(repo / "renamed.json")
    _snapshot(repo, {"src/tests.rs": "test1\n", "src/api_tests.rs": "test2\n",
                     "ruff.schema.json": "新\nunchanged\n", "gone.json": None, "was-binary.json": "text",
                     "new.json": "α\nβ", "nul.json": b"x\0y", "invalid.json": b"\xff"})
    target = git(repo, "hash-object", "-w", "--stdin", input=b"../skills").decode().strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{target},.agents/skills")
    head = commit(repo, "link")
    (repo / "ruff.schema.json").write_bytes(b"\0")
    (repo / "nul.json").write_text("worktree")
    data = _plan(repo, base, head, tmp_path / "plan")
    changes = {item["new_path"] or item["old_path"]: item for item in data["changes"]}
    assert {name: item["category"] for name, item in changes.items()} == {
        "src/tests.rs": "test", "src/api_tests.rs": "test", ".agents/skills": "docs_config",
        "ruff.schema.json": "docs_config", "new.json": "docs_config", "gone.json": "docs_config",
        "renamed.json": "rename_only",
        "nul.json": "binary", "invalid.json": "binary", "was-binary.json": "binary",
    }
    assert "ruff.schema.json: binary" not in data["limitations"]
    assert ".agents/skills: symlink" in data["limitations"]
    metrics = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""), start=base, baseline=base, head=head)
    row = metrics["round"]
    assert row["test_added"] == 2 and row["prod_changed"] == 0
    assert row["docs_config"] == 7 and row["binary_files"] == 3
    assert row["patch_bytes"] == len(git(repo, "diff", "--binary", "--full-index", base, head))


def test_relative_diff_recovers_test_counts_without_publishing_fake_text_hunks(tmp_path):
    repo = _repository(tmp_path)
    path = "tests/test_app.py"
    base = _snapshot(repo, {".gitattributes": "* -diff\n", path: "def test_app():\n    assert '旧'\n"})
    head = _snapshot(repo, {path: "def test_app():\n    assert '新'\n    assert True\n"})
    git(repo, "config", "diff.relative", "true")
    subdir = repo / "tests"
    dest = tmp_path / "plan"
    _, patches = partitions.plan_with_test_patches(
        subdir, partitions.ReviewRange("project", base, head), destination=dest, emit_slices=True)
    change, = json.loads((dest / "plan.json").read_bytes())["changes"]
    assert (change["new_path"], change["category"], change["added"], change["deleted"]) == (path, "test", 2, 1)
    assert patches == {}
    patch = (dest / "slices/s0001.patch").read_bytes()
    assert b"\nGIT binary patch\n" in patch
    git(repo, "read-tree", base)
    git(repo, "apply", "--cached", input=patch)
    assert git(repo, "write-tree") == git(repo, "rev-parse", head + "^{tree}")
    row = slice_metrics.change_metrics(lambda args: (True, git(subdir, *args), ""), start=base, baseline=base, head=head)["round"]
    assert (row["test_added"], row["test_deleted"]) == (2, 1)


def test_numstat_skips_equal_blobs_and_caches_missing_hunks():
    calls = []

    def read(*args):
        calls.append(args)
        if args[0] == "diff":
            return b"diff --git a/b b/b\n"
        return b"old\n" if args[-1] == "old" else b"new\n"

    change = GitChange("100644", "100644", "old", "new", "M", b"a", b"a", None, None)
    same = change._replace(old="same", new="same", after="100755")
    other = change._replace(first=b"b", last=b"b")
    resolved = resolve_numstat([same, change, other], read)
    assert resolved == [same._replace(added=0, deleted=0), change, other]
    assert all("same" not in args for args in calls)
    assert sum(args[0] == "diff" for args in calls) == 1


def test_oversized_binary_probe_preserves_plan_and_peer_metrics(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"main.py": "pass\n"})
    head = _snapshot(repo, {"main.py": "pass\npass\n", "large.bin": bytes(65537)})
    # Exercise both real overflow paths at a smaller limit than the production 128 MiB.
    read = GitMaterials.read

    def bounded(self, *args, limit=65536, **kwargs):
        return read(self, *args, limit=limit, **kwargs)

    monkeypatch.setattr(GitMaterials, "read", bounded)
    data = _plan(repo, base, head, tmp_path / "plan")
    assert {c["new_path"]: c["category"] for c in data["changes"]} == {"large.bin": "binary", "main.py": "prod_code"}
    row = slice_metrics.change_metrics(lambda args: ws_identity._run_git_bytes(repo, args, max_bytes=65536),
                                       start=base, baseline=base, head=head)["round"]
    assert (row["status"], row["files"], row["binary_files"], row["prod_changed"]) == ("ok", 2, 1, 1)
    assert row["limitations"] == ["binary_line_counts_unavailable"]


def test_production_replaced_by_symlink_exceeds_hard_slice_budget(tmp_path):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"model.py": "pass\n" * 25})
    target = git(repo, "hash-object", "-w", "--stdin", input=b"other.py").decode().strip()
    git(repo, "update-index", "--cacheinfo", f"120000,{target},model.py")
    head = commit(repo, "replace production with symlink")
    change, = _plan(repo, base, head, tmp_path / "plan")["changes"]
    assert (change["status"], change["category"], change["deleted"]) == ("T", "prod_code", 25)
    policy = slice_metrics.development_policy({"hard_constraints": {"slice": {"round": {"prod_changed": 2}}}})
    row = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""), policy=policy,
                                       start=base, baseline=base, head=head)["round"]
    assert (row["prod_deleted"], row["prod_changed"], row["docs_config"], row["total_changed"]) == (25, 25, 1, 26)
    assert row["budget_status"] == "exceeded" and row["exceeded_limits"] == ["prod_changed"]


def test_symlink_typechange_reverse_and_equal_oid_under_suppressed_diff(tmp_path):
    repo = _repository(tmp_path)
    payload = b"pass\n" * 6
    base = _snapshot(repo, {".gitattributes": "* -diff\n", "model.py": payload.decode()})
    oid = git(repo, "hash-object", "-w", "--stdin", input=payload).decode().strip()
    git(repo, "update-index", "--cacheinfo", f"120000,{oid},model.py")
    as_link = commit(repo, "replace regular file with equal-oid symlink")
    change, = _plan(repo, base, as_link, tmp_path / "to_link")["changes"]
    assert (change["status"], change["category"], change["added"], change["deleted"]) == ("T", "prod_code", 6, 6)
    row = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""),
                                       start=base, baseline=base, head=as_link)["round"]
    assert (row["prod_deleted"], row["prod_changed"], row["docs_config"], row["total_changed"]) == (6, 6, 6, 12)
    git(repo, "update-index", "--cacheinfo", f"100644,{oid},model.py")
    as_file = commit(repo, "replace symlink with equal-oid regular file")
    rev, = _plan(repo, as_link, as_file, tmp_path / "to_file")["changes"]
    assert (rev["status"], rev["category"], rev["added"], rev["deleted"]) == ("T", "prod_code", 6, 6)
    rev_row = slice_metrics.change_metrics(lambda args: (True, git(repo, *args), ""),
                                           start=as_link, baseline=as_link, head=as_file)["round"]
    assert (rev_row["prod_added"], rev_row["prod_changed"], rev_row["docs_config"], rev_row["total_changed"]) == (6, 6, 6, 12)


@pytest.mark.parametrize("count,size", [(505, 10), (2, 2_600_000)])
def test_large_inventory_exceeds_packet_limits_with_exact_patches(tmp_path, count, size):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    files = {f"part-{i}.txt": "a" * size + str(i) + "\n" for i in range(count)}
    head = _snapshot(repo, files)
    dest = tmp_path / "result"
    data = _plan(repo, base, head, dest, emit_slices=True)
    assert set().union(*_group_paths(data)) == files.keys()
    assert len(data["changes"]) == count
    for group in data["slices"]:
        payload = (dest / "slices" / (group["id"] + ".patch")).read_bytes()
        assert len(payload) == group["totals"]["diff_bytes"]
        assert group["totals"]["files"] <= 20
        assert group["oversize_indivisible"] == (len(payload) > 150000)
        if size > 150000:
            assert group["exceeded_limits"] == ["max_diff_bytes"] and len(payload) > size
    with pytest.raises(ValueError, match="500 selected paths|byte limit"):
        packets.prepare(repo, repository_id="project", base=base, head=head, requirements=repo / "README",
                        destination=tmp_path / "packet")


@pytest.mark.parametrize("comparison", ["base", "merge-base"])
def test_diverged_comparison_cli_and_existing_destination(tmp_path, comparison):
    repo, _, options = make_packet_source(tmp_path)
    dest = tmp_path / "result"
    flag = "--output-dir" if comparison == "base" else "--directory"
    args = ["run", "review", "plan", str(repo), "--repository-id", "project", "--base", options["base"][:9],
            "--head", options["head"][:8], "--comparison", comparison, flag, str(dest)]
    assert cli.main(args) == 0
    raw = (dest / "plan.json").read_bytes()
    data = json.loads(raw)
    common = git(repo, "merge-base", options["base"], options["head"]).decode().strip()
    assert data["base"] == options["base"] and data["head"] == options["head"]
    assert common != options["base"]
    assert data["diff_base"] == (options["base"] if comparison == "base" else common)
    assert not (dest / "slices").exists()
    assert cli.main(args) == 2
    assert (dest / "plan.json").read_bytes() == raw


@pytest.mark.parametrize("comparison", ["base", "merge-base"])
def test_multiple_merge_bases_require_explicit_comparison(tmp_path, comparison):
    repo, _, options = make_packet_source(tmp_path)
    left, right = options["base"], options["head"]
    tips = [git(repo, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit-tree", a + "^{tree}", "-p", a, "-p", b, "-m", "join").decode().strip()
            for a, b in [(left, right), (right, left)]]
    dest = tmp_path / "result"
    if comparison == "merge-base":
        with pytest.raises(ValueError, match="unique merge-base"):
            _plan(repo, tips[0], tips[1], dest, comparison=comparison)
        assert not dest.exists()
    else:
        assert _plan(repo, tips[0], tips[1], dest, comparison=comparison)["diff_base"] == tips[0]


@pytest.mark.parametrize("limits,exceeded", [
    ({"max_files": 1}, ["max_files"]),
    ({"target_loc": 1, "max_loc": 2, "max_diff_bytes": 50}, ["max_loc", "max_diff_bytes"]),
])
def test_cycles_config_and_import_order_with_static_signatures(tmp_path, limits, exceeded):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    head = _snapshot(repo, {"pkg/b.py": "from .a import run\nimport missing\ndef load(): import missing\n", "pyproject.toml": "[project]\n",
                            "pkg/a.py": "from . import b\ndef run(x: int) -> int: return x\n",
                            "caller.py": "import pkg.a\n", "broken.py": "def invalid(:\n",
                            "large.py": "#" * 300000, "src/dup.py": "a=1", "dup.py": "b=2",
                            "client.py": "import dup\n"})
    dest = tmp_path / "result"
    data = _plan(repo, base, head, dest, **limits)
    groups = _group_paths(data)
    cycle = groups.index({"pkg/a.py", "pkg/b.py"})
    config = groups.index({"pyproject.toml"})
    caller = groups.index({"caller.py"})
    assert config < cycle < caller
    group = data["slices"][cycle]
    assert group["oversize_indivisible"] and group["exceeded_limits"] == exceeded
    assert group["depends_on"] == [data["slices"][config]["id"]]
    assert group["id"] in data["slices"][caller]["depends_on"]
    assert {"missing", "dup"} <= {item["module"] for item in data["unresolved_edges"]}
    assert sum(item["module"] == "missing" for item in data["unresolved_edges"]) == 1
    index = json.loads((dest / "interface_index.json").read_bytes())
    assert index["inventory_sha256"] == data["inventory_sha256"]
    assert "run(x: int) -> int" in {entry["signature"] for entry in index["declarations"]}
    assert all(any(name in note for note in index["limitations"]) for name in ("broken.py", "large.py"))


@pytest.mark.parametrize("name", ["test_alpha.go", "alpha_test.rs", "alpha_tests.rs"])
def test_soft_pairing_and_deterministic_byte_ceilings(tmp_path, name):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    head = _snapshot(repo, {"lib/alpha.c": "int a;\n", "lib/other.c": "int b;\n", f"tests/{name}": "test\n"})
    results = [tmp_path / key for key in ("first", "second")]
    first, second = [_plan(repo, base, head, dest, emit_slices=True, max_files=2) for dest in results]
    assert first == second
    assert _group_paths(first)[0] == {"lib/alpha.c", f"tests/{name}"}
    for path in results[0].rglob("*"):
        if path.is_file():
            assert path.read_bytes() == (results[1] / path.relative_to(results[0])).read_bytes()
    limit = first["slices"][0]["totals"]["diff_bytes"] - 1
    split = _plan(repo, base, head, tmp_path / "split", max_diff_bytes=limit)
    assert split["inventory_sha256"] == first["inventory_sha256"]
    assert all(s["totals"]["diff_bytes"] <= limit for s in split["slices"])


@pytest.mark.parametrize("fault", ["max_files", "max_diff_bytes", "target_loc", "max_loc", "ref", "missing", "existing"])
def test_invalid_inputs_and_missing_objects_never_publish(tmp_path, fault):
    repo, _, options = make_packet_source(tmp_path)
    dest = tmp_path / "result"
    if fault == "existing":
        dest.mkdir()
    marker = tmp_path / "fetch"
    git(repo, "config", "remote.origin.url", f"ext::touch {marker}")
    git(repo, "config", "remote.origin.promisor", "true")
    head = {"ref": "HEAD", "missing": "f" * 40}.get(fault, options["head"])
    limits = {fault: (1 if fault == "max_loc" else 0)} if fault in partitions.DEFAULT_LIMITS else {}
    with pytest.raises(ValueError):
        _plan(repo, options["base"], head, dest, **limits)
    assert not marker.exists()
    assert (dest.is_dir() and not list(dest.iterdir())) if fault == "existing" else not dest.exists()


@pytest.mark.parametrize("failure", [True, False])
def test_no_target_execution_or_partial_slice_publication(tmp_path, failure, monkeypatch):
    repo = _repository(tmp_path)
    marker = tmp_path / "executed"
    base = _snapshot(repo, {"README": "start"})
    head = _snapshot(repo, {"main.py": f"open({str(marker)!r}, 'w').close()\n", ".gitattributes": "*.py diff=custom\n"})
    git(repo, "config", "diff.custom.textconv", f"touch {marker}")
    git(repo, "config", "diff.external", f"touch {marker}")
    (repo / "main.py").write_text("dirty worktree", encoding="utf-8")
    dest = tmp_path / "result"
    if failure:
        original = type(dest).write_bytes

        def write(path, content):
            if path.name == "plan.json":
                raise OSError("disk full")
            return original(path, content)

        monkeypatch.setattr(type(dest), "write_bytes", write)
        with pytest.raises(OSError, match="disk full"):
            _plan(repo, base, head, dest, emit_slices=True)
        assert os.listdir(tmp_path) == ["repo"]
    else:
        _plan(repo, base, head, dest, emit_slices=True)
        assert b"dirty worktree" not in (dest / "slices/s0001.patch").read_bytes()
    assert not marker.exists()


@pytest.mark.parametrize("content", [b"bad utf8: \xff\n", b"x" * (4 * 1024 * 1024 + 1)], ids=["encoding", "size"])
def test_unattachable_patch_and_gitlink_remain_accounted_for(tmp_path, content):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    (repo / "article.txt").write_bytes(content)
    git(repo, "add", "article.txt")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{base},vendor")
    head = commit(repo, "add gitlink")
    dest = tmp_path / "result"
    result = _plan(repo, base, head, dest, emit_slices=True, max_files=1)
    assert _group_paths(result) == [{"article.txt"}, {"vendor"}]
    assert not result["slices"][0]["evidence_attachable"]
    assert any("submodule" in note for note in result["limitations"])
    assert content in (dest / "slices/s0001.patch").read_bytes()


def test_rename_limit_warning_preserves_inventory_and_reports_limitation(tmp_path):
    repo = _repository(tmp_path)
    git(repo, "config", "diff.renameLimit", "1")
    before = {f"old{i}.py": f"x = {i}\n" for i in range(3)}
    base = _snapshot(repo, before)
    after = {f"new{i}.py": f"y = {i}\n" for i in range(3)}
    head = _snapshot(repo, dict.fromkeys(before) | after)
    data = _plan(repo, base, head, tmp_path / "result")
    assert "rename_detection_truncated" in data["limitations"]
    assert set().union(*_group_paths(data)) == before.keys() | after.keys()
    assert len(data["changes"]) == 6
    git(repo, "config", "diff.renameLimit", "100")
    (repo / ".gitattributes").write_text("*.py -invalid!name\n")
    invalid = _snapshot(repo, {"other.py": "pass\n"})
    with pytest.raises(ValueError, match="Git material read failed"):
        _plan(repo, base, invalid, tmp_path / "invalid")


def test_dunder_guard_in_method_keeps_lazy_import(tmp_path):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    head = _snapshot(repo, {"dep.py": "", "a.py": """class C:
    def run(self):
        from typing import TYPE_CHECKING as __class__
        if __class__: import dep
"""})
    edge, = _plan(repo, base, head, tmp_path / "plan")["interface_edges"]
    assert (edge["source"], edge["target"], edge["scope"]) == ("a.py", "dep.py", "lazy")


def test_dotted_root_filename_is_not_an_import_target(tmp_path):
    repo = _repository(tmp_path)
    files = {"src.typing.py": "", "a.py": "import typing\n"}
    _snapshot(repo, files)
    assert {"typing", "src.typing"}.isdisjoint(topology.module_index(files))
    assert topology.repo_health(repo)["dependency_edges"] == []


def test_type_guards_preserve_else_and_real_lazy_cycle_edges(tmp_path):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    head = _snapshot(repo, {
        "a.py": """if TYPE_CHECKING:
    import b
if typing.TYPE_CHECKING:
    import c
else:
    class Eager:
        import d
if TYPE_CHECKING and enabled:
    import e
""",
        "b.py": "import a\n", "c.py": "import a\n", "e.py": "import a\n",
        "d.py": "class Lazy:\n    async def run(self):\n        import a\n",
    })
    dest = tmp_path / "plan"
    data = _plan(repo, base, head, dest, max_files=1, emit_slices=True)
    group, = [g for g in data["slices"] if g["oversize_indivisible"]]
    assert group["cycle_edges"] == [
        {"from": "a.py", "to": "d.py", "kind": "top_level"},
        {"from": "d.py", "to": "a.py", "kind": "lazy"},
    ]
    assert group["totals"]["files"] == 2 and len(data["slices"]) == 4
    saved = json.loads((dest / "slices" / (group["id"] + ".json")).read_bytes())
    assert saved["cycle_edges"] == group["cycle_edges"]


def test_only_interactive_planning_resolves_local_refs_and_rejects_ambiguity(tmp_path, capsys):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"README": "start"})
    git(repo, "branch", "target", base)
    head = _snapshot(repo, {"api.py": "pass\n"})
    args = [str(repo), "--repository-id", "local", "--base", "target", "--head", "HEAD", "--directory"]
    assert cli.main(["run", "review", "plan", *args, str(tmp_path / "plan")]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["base"], receipt["head"]) == (base, head)
    args[4] = base
    assert cli.main(["run", "review", "prepare", *args, str(tmp_path / "packet"),
                     "--requirements", str(repo / "README")]) == 2
    assert "hexadecimal" in capsys.readouterr().err
    git(repo, "tag", "target", head)
    git(repo, "config", "core.warnAmbiguousRefs", "false")
    for ref in ("target", "missing"):
        args[4] = ref
        assert cli.main(["run", "review", "plan", *args, str(tmp_path / "bad")]) == 2
        assert not (tmp_path / "bad").exists()


@pytest.mark.parametrize(("expected", "files"), [
    ("not-applicable", {"notes.md": "docs only"}),
    ("ok", {"test_valid.py": "def test_valid(): assert True\n"}),
    ("partial", {"test_valid.py": "", "test_error.py": "def (:"}),
    ("error", {"test_error.py": "def (:"}),
    ("unavailable", {"test_big.py": "#" * (1024 * 1024 + 1)}),
], ids=["docs", "ok", "partial", "error", "oversize"])
def test_shared_coverage_contract_and_plan_schema(tmp_path, expected, files):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"base.md": "base"})
    head = _snapshot(repo, files)
    out = tmp_path / "index"
    index = build_compaction_index(repo, base, head, out_dir=out)
    data = json.loads((out / "plan.json").read_bytes())
    schema = json.loads((DATA_ROOT / "schemas/review-plan.json").read_bytes())
    assert tuple(schema["properties"]["coverage"]["properties"]["status"]["enum"]) == hygiene.COVERAGE_STATES
    validator = Draft202012Validator(schema)
    validator.validate(data)
    assert not validator.is_valid({k: v for k, v in data.items() if k != "coverage"})
    assert not validator.is_valid(data | {"coverage": data["coverage"] | {"status": "ambiguous"}})
    packet = dict(changes=[dict(path=p, status="A", after=dict(git_object=p)) for p in files],
                  source=dict(blobs={p: dict(text=text) for p, text in files.items()}))
    for row in (data["coverage"], topology.repo_health(repo, head)["coverage"], index["coverage"],
                index["test_hygiene"], hygiene.analyze_packet(packet)):
        assert row["status"] == expected and row["language_scope"] == "python-only"
        assert row["eligible_paths"] == row["analyzed_paths"] + row["omitted_paths"]
        assert row["omitted_paths"] == sum(row["skip_counts"].values())
        assert row["omitted_examples"].keys() == row["skip_counts"].keys()
        assert row["unsupported_paths"] >= 0


@pytest.mark.parametrize("broken_head", [False, True])
def test_base_omissions_are_separate_from_whole_head_and_charge_one_test(tmp_path, broken_head):
    repo = _repository(tmp_path)
    base = _snapshot(repo, {"test_case.py": "bad (", "lib.py": "ok = True\n"})
    head = _snapshot(repo, {"test_case.py": "bad [" if broken_head else "def test_run(): pass\n"})
    report = build_compaction_index(repo, base, head)
    head_coverage = report["coverage"]
    assert head_coverage["status"] == "partial"
    assert (head_coverage["analyzed_paths"], head_coverage["omitted_paths"]) == (2 - broken_head, int(broken_head))
    assert head_coverage["base"]["status"] == "error"
    assert head_coverage["base"]["omitted_examples"] == {"syntax-error": ["test_case.py"]}
    hints = report["test_hygiene"]
    assert hints["status"] == "error" and hints["skip_counts"] == {"syntax-error": 1}
    assert hints["eligible_paths"] == hints["omitted_paths"] == 1 and not hints["analyzed_paths"]
