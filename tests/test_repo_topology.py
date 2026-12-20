"""Git-backed milestone audits and coverage shared with diff advisories."""

import hashlib
import json
import os
import subprocess
import warnings
from datetime import UTC, datetime

import pytest
from fixtures.git_support import commit_files, init_git_repo
from fixtures.review_support import packet_commit, packet_git

from ergora.autopilot.workspace.git import identity
from ergora.autopilot.workspace.receipts import capture
from ergora.interfaces import cli
from ergora.review import hotspots, hygiene, module_shape, packets, topology
from ergora.review.compaction_index import build_compaction_index
from ergora.storage.git import GitMaterials, GitMaterialSizeError


def test_runtime_components_keep_concrete_witnesses_and_type_only_edges_separate(tmp_path):
    repo = tmp_path / "repo"
    head = init_git_repo(repo, {
        "src/one/__init__.py": "",
        "src/one/a.py": "from two import b\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import three.c\n",
        "src/two/b.py": "def run():\n    import one.a\n",
        "src/three/c.py": "import one.a\n",
        "src/one/helper.py": "from . import a\n",
        "src/cli/__main__.py": "import cli.peer.run\n",
        "src/cli/peer/run.py": "import cli.base\n",
        "src/cli/base.py": "ready = True\n",
        "readme.md": "Material",
    })
    (repo / "src/one/a.py").write_text("this is invalid !")
    (repo / "extra.py").write_text("import two.b")
    data = topology.repo_health(repo, head[:12])
    assert (data["schema_version"], data["authority_effect"], data["scope"]) == (1, "none", "whole-repo")
    assert data["revision"] == head and data["counts"]["files"] == 9
    assert [(e["source"], e["target"]) for e in data["dependency_edges"] if e["source"].startswith("src/cli/")] == [
        ("src/cli/__main__.py", "src/cli/peer/run.py"), ("src/cli/peer/run.py", "src/cli/base.py")]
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


@pytest.mark.parametrize(("binding", "guard"), [
    ("import typing as t", "t.TYPE_CHECKING"), ("from typing import TYPE_CHECKING as TC", "TC"),
])
def test_aliased_typing_guards_exclude_runtime_cycles_in_audit_and_plan(tmp_path, binding, guard):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    head = commit_files(repo, "guard", {
        "p/a.py": f"{binding}\nif {guard}:\n    import q.b\nelse:\n    import r.c\n",
        "q/b.py": "import p.a\n", "r/c.py": "pass\n",
    })
    data = topology.repo_health(repo)
    assert data["dependency_components"] == {"module": [], "package": [], "directory": []}
    assert [(e["target"], e["scope"]) for e in data["dependency_edges"]] == [
        ("q/b.py", "type_checking"), ("r/c.py", "top_level"), ("p/a.py", "top_level")]
    plan = build_compaction_index(repo, base, head, limits={"max_files": 1})
    assert len(plan["slices"]) == 3 and all(not s["cycle_edges"] for s in plan["slices"])


@pytest.mark.parametrize(("body", "scope"), [
    ("def run(check=True):\n    USE\nrun()", "lazy"),
    ("def run():\n    [(check := True) for _ in (0,)]\n    USE\nrun()", "lazy"),
    ("for _ in range(2):\n    USE\n    check = True", "top_level"),
    ("i = 0\nwhile i < 2:\n    USE\n    i += 1\n    check = True", "top_level"),
    ("try: check = True\nexcept ValueError: from typing import TYPE_CHECKING as check\nUSE", "top_level"),
    ("match 1:\n    case 1: check = True\n    case _: from typing import TYPE_CHECKING as check\nUSE", "top_level"),
    ("for check in (True,): break\nelse: from typing import TYPE_CHECKING as check\nUSE", "top_level"),
    ("def init(flag=(check := True)): pass\nUSE", "top_level"),
    ("[(lambda x=(check := True): x) for _ in (0,)]\nUSE", "top_level"),
    ("for i in range(2):\n    if i: check = True; run()\n    from typing import TYPE_CHECKING as check\n"
     "    def run():\n        USE", "lazy"),
    ("def enable(): global check; check = True\ndef run():\n    USE\nenable()\nrun()", "lazy"),
    ("def outer():\n    from typing import TYPE_CHECKING as check\n    def enable(): nonlocal check; check = True\n"
     "    def run():\n        USE\n    enable()\n    run()\nouter()", "lazy"),
], ids=["parameter", "walrus", "for", "while", "except", "match", "break", "default", "lambda", "delayed", "global", "nonlocal"])
def test_shadowed_guard_keeps_runtime_cycle_and_production_caller(tmp_path, body, scope):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    source = body.replace("USE", "if check: from q.b import serve; serve()")
    _assert_guard_cycle(repo, base, f"from typing import TYPE_CHECKING as check\n{source}\n", scope)


@pytest.mark.parametrize(("body", "scope"), [
    ("__check = True\n    if _C__check: USE", "top_level"),
    ("def run():\n        __check = True\n        if _C__check: USE\n    run()", "lazy"),
])
def test_mangled_guard_conflicts_with_class_private_binding(tmp_path, body, scope):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    source = body.replace("USE", "from q.b import serve; serve()")
    _assert_guard_cycle(repo, base, f"from typing import TYPE_CHECKING as _C__check\nclass C:\n    {source}\n", scope)


def _assert_guard_cycle(repo, base, source, scope):
    head = commit_files(repo, "runtime", {
        "p/a.py": source,
        "q/b.py": "import p.a\ndef serve(): pass\n",
    })
    groups = topology.repo_health(repo)["dependency_components"]
    for projection, members in [("module", ["p/a.py", "q/b.py"]), ("package", ["p", "q"]), ("directory", ["p", "q"])]:
        group, = groups[projection]
        assert group["members"] == members
    index = build_compaction_index(repo, base, head, limits={"max_files": 1})
    part, = index["slices"]
    assert part["oversize_indivisible"] and part["paths"] == ["p/a.py", "q/b.py"]
    assert {"from": "p/a.py", "to": "q/b.py", "kind": scope} in part["cycle_edges"]
    serve, = (s for s in index["symbols"] if s["qualname"] == "serve")
    assert serve["classification"] == "live_internal" and serve["callers"] == ["p/a.py"]


@pytest.mark.parametrize(("binding", "guard"), [
    ("import typing as t", "t.TYPE_CHECKING"), ("from typing import TYPE_CHECKING as tc", "tc"),
])
def test_function_local_guard_excludes_lazy_cycle_and_type_only_caller(tmp_path, binding, guard):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    head = commit_files(repo, "local", {
        "p/a.py": f"def f():\n    {binding}\n    if {guard}:\n        from q.b import X\n",
        "q/b.py": "import p.a\nclass X: pass\n",
    })
    report = topology.repo_health(repo)
    assert not any(report["dependency_components"].values())
    assert report["dependency_edges"][0]["scope"] == "type_checking"
    index = build_compaction_index(repo, base, head, limits={"max_files": 1})
    assert len(index["slices"]) == 2
    assert any(s["qualname"] == "X" for s in index["dead_candidates"])


def test_any_conflicting_binding_disqualifies_a_guard_across_scopes():
    tree = hygiene.parse_python("""check = True
if check: import before
from typing import TYPE_CHECKING as check
if check: import typed
from typing import TYPE_CHECKING as flag
def f():
    for flag in values:
        if flag: import loop
def g():
    global flag
    if flag: import uncertain
def h():
    with resource() as flag:
        if flag: import context
def outer():
    from typing import TYPE_CHECKING as flag
    def inner():
        nonlocal flag
        if flag: import nested
class Owner:
    flag = True
    if flag: import class_body
    def method(self):
        if flag: import method_type
from typing import TYPE_CHECKING as check
items = [check for check in values]
if check: import still_typed
import other as check
if check: import after
""", "example.py")
    scopes = {item.module: item.scope for item in topology.extract_imports(tree, "example.py")}
    assert "type_checking" not in scopes.values()
    assert scopes["typed"] == scopes["still_typed"] == "top_level"
    assert {name for name, scope in scopes.items() if scope == "lazy"} == {"loop", "uncertain", "context", "nested", "method_type"}
    assert scopes["before"] == scopes["class_body"] == scopes["after"] == "top_level"


@pytest.mark.parametrize("block", [
    "try: raise ValueError\nexcept ValueError as check:\n    if check: import dep",
    "match True:\n    case check:\n        if check: import dep",
])
def test_capture_disqualifies_only_the_bound_guard(block):
    tree = hygiene.parse_python(f"""from typing import TYPE_CHECKING as check, TYPE_CHECKING as clean
{block}
if clean: import peer
""", "use.py")
    scopes = {item.module: item.scope for item in topology.extract_imports(tree, "use.py")}
    assert (scopes["dep"], scopes["peer"]) == ("top_level", "type_checking")


def test_class_private_guard_can_resolve_to_a_mangled_binding():
    tree = hygiene.parse_python("""from typing import TYPE_CHECKING as __check
class C:
    _C__check = True
    if __check: import dep
""", "use.py")
    assert list(topology.extract_imports(tree, "use.py"))[-1].scope == "top_level"


def test_dotted_filename_does_not_shadow_stdlib_typing(tmp_path):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    head = commit_files(repo, "dotted", {
        "src.typing.py": "TYPE_CHECKING = True\n",
        "p/a.py": "import typing\nif typing.TYPE_CHECKING: from q.b import serve; serve()\n",
        "q/b.py": "import p.a\ndef serve(): pass\n",
    })
    assert not any(topology.repo_health(repo)["dependency_components"].values())
    index = build_compaction_index(repo, base, head, limits={"max_files": 1})
    assert len(index["slices"]) == 3 and all(not s["cycle_edges"] for s in index["slices"])
    assert any(s["qualname"] == "serve" for s in index["dead_candidates"])


@pytest.mark.parametrize(("path", "guard"), [
    ("typing.py", "check"), ("src/typing.py", "typing.TYPE_CHECKING"),
    ("typing/__init__.py", "check"), ("src/typing/__init__.py", "typing.TYPE_CHECKING"),
])
def test_local_typing_keeps_runtime_edges_and_callers_at_both_endpoints(tmp_path, path, guard):
    repo = tmp_path / "repo"
    prefix = "import typing\nfrom typing import TYPE_CHECKING as check\n"
    base = init_git_repo(repo, {
        path: "TYPE_CHECKING = True\n",
        "p/a.py": f"{prefix}if {guard}: from q.b import old; old()\n",
        "q/b.py": "def old(): pass\n",
    })
    head = commit_files(repo, "switch caller", {
        "p/a.py": f"{prefix}if {guard}: from q.b import serve; serve()\n",
        "q/b.py": "import p.a\ndef old(): pass\ndef serve(): pass\n",
    })
    cycle, = topology.repo_health(repo)["dependency_components"]["module"]
    assert cycle["members"] == ["p/a.py", "q/b.py"]
    index = build_compaction_index(repo, base, head, limits={"max_files": 1})
    part, = index["slices"]
    assert {"from": "p/a.py", "to": "q/b.py", "kind": "top_level"} in part["cycle_edges"]
    symbols = {s["qualname"]: s for s in index["symbols"]}
    assert symbols["serve"]["callers"] == ["p/a.py"]
    assert symbols["old"]["diff_provenance"] == "orphaned_by_diff"


def test_uncertain_and_rebound_guards_retain_runtime_imports():
    tree = hygiene.parse_python("""check = True
for item in items:
    from typing import TYPE_CHECKING as check
    if check: import typed
if check: import after_loop
t = other
try:
    import typing as t
except ImportError:
    if t.TYPE_CHECKING: import fallback
import typing as t, other as t
if t.TYPE_CHECKING: import after_import
from typing import TYPE_CHECKING as check
def run():
    if check: import late
check = True
run()
""", "example.py")
    scopes = {item.module: item.scope for item in topology.extract_imports(tree, "example.py")}
    assert scopes["typed"] == "top_level"
    assert scopes["after_loop"] == scopes["fallback"] == scopes["after_import"] == "top_level"
    assert scopes["late"] == "lazy"


def test_reimports_never_restore_a_modified_guard_on_back_edges():
    tree = hygiene.parse_python("""async def run(items):
    from typing import TYPE_CHECKING as check
    async for item in items:
        if check: import reachable
        [(check := True) for _ in (0,)]
    for item in items:
        from typing import TYPE_CHECKING as check
        if check: import typed
        check = True
    from typing import TYPE_CHECKING as check
    while items:
        if check: import isolated
        def nested(): check = True
        [(lambda: (check := True)) for check in items]
""", "loops.py")
    scopes = {item.module: item.scope for item in topology.extract_imports(tree, "loops.py")}
    assert scopes["reachable"] == "lazy"
    assert scopes["typed"] == scopes["isolated"] == "lazy"


@pytest.mark.parametrize("binding", [
    "if enabled: import typing as t", "for _ in (): import typing as t", "while enabled: import typing as t",
    "try: import typing as t\nexcept ImportError: pass", "match x:\n    case 1: import typing as t",
    "with ctx: import typing as t", "class C: import typing as t", "def f(): import typing as t",
    "import typing as t\nfrom typing import TYPE_CHECKING as t", "from other import *\nimport typing as t",
    "import typing as t, typing as peer\npeer.TYPE_CHECKING = True",
])
def test_guard_requires_an_unambiguous_dominating_import(binding):
    tree = hygiene.parse_python(f"{binding}\nif t.TYPE_CHECKING: import dep\nif t: import other", "use.py")
    assert [i.scope for i in topology.extract_imports(tree, "use.py")][-2:] == ["top_level", "top_level"]


def test_clean_guards_are_active_only_after_import_in_enclosing_scope():
    tree = hygiene.parse_python("""if check: import before
async def outer():
    from typing import TYPE_CHECKING as check
    def inner():
        if check: import nested
if check: import after
if TYPE_CHECKING: import bare
if typing.TYPE_CHECKING: import qualified
""", "use.py")
    scopes = {item.module: item.scope for item in topology.extract_imports(tree, "use.py")}
    assert scopes["before"] == scopes["after"] == "top_level"
    assert scopes["bare"] == scopes["qualified"] == scopes["nested"] == "type_checking"


@pytest.mark.parametrize("expr", [
    "[(check := True) for _ in (0,)]", "{(check := True) for _ in (0,)}",
    "{k: (check := True) for k in (0,)}", "any((check := True) for _ in (0,))",
    "[[(check := True) for _ in (0,)] for _ in (0,)]",
])
def test_comprehension_rebinds_module_guard_and_delayed_lookup(expr):
    tree = hygiene.parse_python(f"""from typing import TYPE_CHECKING as check
def run():
    if check: import delayed
{expr}
if check: import immediate
run()
""", "example.py")
    scopes = {item.module: item.scope for item in topology.extract_imports(tree, "example.py")}
    assert (scopes["delayed"], scopes["immediate"]) == ("lazy", "top_level")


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
        "middle.py": '"""Title\n# heading\n"""\n' + "x = 1\n" * 32,
        "upper.py": '# comment\ntext = "one\u2028two"\n' + "x = 1\n" * 599,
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


def test_runtime_aliases_are_ordered_and_local_to_their_scope(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "api.py": "def unpack(row):\n    a, b, c = row\n",
        "use.py": """from json import loads as read
from ast import parse as read
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from json import loads as read
read(text)
def first():
    from json import loads as read
    read(text)
    from api import unpack as send
    send((1, 2, 3))
def second():
    from ast import parse as read
    read(text)
    from other import send
    send((4, 5, 6))
""",
    })
    report = topology.repo_health(repo)
    assert report["primitive_scatter"]["ast_parse"] == dict(
        distinct_files=1, occurrences=2, sites=["use.py:6"], truncated=False)
    assert report["parameter_bundles"][0]["caller_pack"] == "use.py:11"


def test_local_bindings_mask_primitive_and_tuple_pack_aliases(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "api.py": "def unpack(row):\n    a, b, c = row\n",
        "use.py": """from ast import parse as read
from api import unpack as send
[read("42") for read in values]
(lambda read: read("42"))(int)
def load(read, send):
    send((1, 2, 3))
    return read('42')
def local():
    read, send = int, tuple
    send((4, 5, 6))
    return read('42')
def nested():
    def read(text): return int(text)
    class send: pass
    send((7, 8, 9))
    return read('42')
""",
    })
    report = topology.repo_health(repo)
    assert report["primitive_scatter"]["ast_parse"]["occurrences"] == 0
    assert report["parameter_bundles"][0]["caller_pack"] is None


def test_comprehension_masks_enclosing_call_aliases(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "api.py": "def unpack(row):\n    a, b, c = row\n",
        "use.py": """from ast import parse as read
from api import unpack as send
[(lambda: (read := int)) for read in (int,)]
read('42')
[((read := int), (send := tuple)) for _ in (0,)]
read('42')
send((1, 2, 3))
""",
    })
    report = topology.repo_health(repo)
    assert report["primitive_scatter"]["ast_parse"]["occurrences"] == 1
    assert report["parameter_bundles"][0]["caller_pack"] is None


def test_call_aliases_are_isolated_between_branches_and_join_by_agreement(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "api.py": "def unpack(row):\n    a, b, c = row\n",
        "use.py": """def load(flag, read, send):
    if flag:
        from ast import parse as read, parse as shared
        from api import unpack as send
    else:
        read('42')
        send((1, 2, 3))
        from ast import parse as shared
    read('42')
    send((1, 2, 3))
    shared('42')
""",
    })
    report = topology.repo_health(repo)
    assert report["primitive_scatter"]["ast_parse"] == dict(
        distinct_files=1, occurrences=1, sites=["use.py:11"], truncated=False)
    assert report["parameter_bundles"][0]["caller_pack"] is None


@pytest.mark.parametrize("block", [
    "for _ in ():\n    from ast import parse as read",
    "while False:\n    from ast import parse as read",
    "try: from ast import parse as read\nexcept ImportError: read('1')",
    "try: from ast import parse as read\nexcept* ImportError: read('1')",
    "match 2:\n    case 1: from ast import parse as read\n    case _: read('1')",
])
def test_optional_imports_do_not_leak_to_peers_or_past_join(tmp_path, block):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": f"read = int\n{block}\nread('2')\n"})
    assert topology.repo_health(repo)["primitive_scatter"]["ast_parse"]["occurrences"] == 0


@pytest.mark.parametrize("handler", ["except", "except*"])
def test_handler_masks_try_rebindings_but_keeps_unaffected_aliases(tmp_path, handler):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": f"""from ast import parse as read, parse as peer
try:
    read = int
    raise ValueError
{handler} ValueError:
    read('42')
    peer('42')
else:
    peer = int
"""})
    assert topology.repo_health(repo)["primitive_scatter"]["ast_parse"]["sites"] == ["use.py:7"]


@pytest.mark.parametrize(("handler", "error", "count", "first"), [
    ("except*", "ExceptionGroup('both', [ValueError(), TypeError()])", 1, "use.py:6"),
    ("except", "TypeError()", 2, "use.py:5"),
])
def test_only_star_handlers_mask_earlier_handler_writes(tmp_path, handler, error, count, first):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": f"""from ast import parse as read, parse as peer
try: raise {error}
{handler} ValueError: read = int
{handler} TypeError:
    read('42')
    peer('42')
"""})
    scatter = topology.repo_health(repo)["primitive_scatter"]["ast_parse"]
    assert (scatter["occurrences"], scatter["sites"]) == (count, [first])


def test_aliases_survive_agreement_across_handlers_and_exhaustive_cases(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": """try:
    from ast import parse as read
except ImportError:
    from ast import parse as read
finally:
    read('1')
match flag:
    case 1: from ast import parse as load
    case _: from ast import parse as load
load('2')
"""})
    assert topology.repo_health(repo)["primitive_scatter"]["ast_parse"]["occurrences"] == 2


def test_definition_headers_bind_in_enclosing_scope_and_lambda_body_is_delayed(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": """from ast import parse as read
class C:
    run = staticmethod(lambda x=read('1'): read('2'))
from json import loads as read
from ast import parse as parse_text
from ast import parse as header
def load():
    header('1')
    def init(*, flag=(header := int)): pass
if enabled:
    from ast import parse as reader
    later = lambda: reader('3')
reader = int
[(lambda x=(parse_text := int): x) for _ in (0,)]
parse_text('2')
"""})
    assert topology.repo_health(repo)["primitive_scatter"]["ast_parse"] == dict(
        distinct_files=1, occurrences=1, sites=["use.py:3"], truncated=False)


def test_class_comprehension_uses_class_only_for_first_iterable_and_captures_locals(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": """from ast import parse as read
class Loader:
    from json import loads as read
    trees = [read('1') for _ in read('[1]')]
    funcs = [lambda: read('2') for read in (int,)]
    more = {read('3') for _ in (0,) if read('4')}
    pairs = {i: read('5') for _ in (0,) for i in read('6')}
    lazy = (read('7') for _ in (0,))
"""})
    assert topology.repo_health(repo)["primitive_scatter"]["ast_parse"] == dict(
        distinct_files=1, occurrences=6, sites=["use.py:4"], truncated=False)


def test_class_lambda_defaults_use_class_and_body_uses_method_closure(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": """from ast import parse as read
class Loader:
    from json import loads as read
    run = staticmethod(lambda x=read('1'):
                       read('2'))
    def method(self): return read('3')
"""})
    scatter = topology.repo_health(repo)["primitive_scatter"]
    assert scatter["ast_parse"] == dict(distinct_files=1, occurrences=2, sites=["use.py:5"], truncated=False)


def test_type_only_writes_do_not_mask_runtime_calls(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {
        "api.py": "def unpack(row):\n    a, b, c = row\n",
        "use.py": """from ast import parse as read
from api import unpack as send
from typing import TYPE_CHECKING, TYPE_CHECKING as check
if TYPE_CHECKING:
    read = int
if check:
    def send(row): pass
    read = str
else:
    send((1, 2, 3))
read('42')
""",
    })
    report = topology.repo_health(repo)
    assert report["primitive_scatter"]["ast_parse"]["sites"] == ["use.py:11"]
    assert report["parameter_bundles"][0]["caller_pack"] == "use.py:10"


def test_class_body_snapshots_aliases_while_methods_use_runtime_globals(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"defaults.py": """from ast import parse as read
class Defaults:
    tree = read('x')
    def load(self): return read('42')
from json import loads as read
"""})
    scatter = topology.repo_health(repo)["primitive_scatter"]
    assert scatter["ast_parse"] == dict(distinct_files=1, occurrences=1, sites=["defaults.py:3"], truncated=False)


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
    args = ["review", "repo-health", "--repo", str(repo), "--rev", revision, "--json", "--churn-days", "1"]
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


@pytest.mark.parametrize(("failure", "reason"), [(RecursionError, "ast-depth-limit"), (MemoryError, "memory-limit")])
def test_measurement_limits_are_unavailable(tmp_path, monkeypatch, failure, reason):
    repo = tmp_path / "repo"
    init_git_repo(repo)

    def exhausted(*args, **kwargs):
        raise failure

    monkeypatch.setattr(module_shape, "measure", exhausted)
    coverage = topology.repo_health(repo)["coverage"]
    assert coverage["status"] == "unavailable" and coverage["skip_counts"] == {reason: 1}


@pytest.mark.parametrize(("failure", "status"), [
    (GitMaterialSizeError("limit"), "unavailable"), (subprocess.TimeoutExpired("log", 60), "unavailable"),
    (ValueError("invalid history"), "error"),
])
def test_churn_distinguishes_resource_limits_from_invalid_history(tmp_path, monkeypatch, failure, status):
    repo = tmp_path / "repo"
    init_git_repo(repo)
    read = GitMaterials.read

    def limited(reader, command, *args, **kwargs):
        if command == "log":
            raise failure
        return read(reader, command, *args, **kwargs)

    monkeypatch.setattr(GitMaterials, "read", limited)
    coverage = topology.repo_health(repo, churn_days=1)["coverage"]
    assert coverage["status"] == "ok" and coverage["churn"]["status"] == status


def test_history_commit_limit_is_only_partial_when_boundary_falls_within_window(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-01T00:00:00Z")
    init_git_repo(repo, {"code.py": "a = 1"})
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-10T00:00:00Z")
    commit_files(repo, "recent1", {"code.py": "a = 2"})
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2001-01-11T00:00:00Z")
    revision = commit_files(repo, "recent2", {"code.py": "a = 3"})
    monkeypatch.setattr(topology, "_COMMITS", 2)

    ok_coverage: dict = {"limitations": []}
    ok_touches = topology.history_touches(GitMaterials(repo), revision, 5, ok_coverage)
    assert ok_coverage["churn"]["status"] == "ok"
    assert ok_touches["code.py"] == 2

    partial_coverage: dict = {"limitations": []}
    partial_touches = topology.history_touches(GitMaterials(repo), revision, 15, partial_coverage)
    assert partial_coverage["churn"]["status"] == "partial"
    assert any("commit limit" in reason.lower() for reason in partial_coverage["limitations"])
    assert partial_touches["code.py"] == 2


def test_summary_preserves_totals_and_binds_details_without_overwriting(tmp_path, capsys, monkeypatch):
    repo, out = tmp_path / "repo", tmp_path / "out"
    # Exact membership of this cycle alone exceeds the summary budget.
    names = [f"module_{i}_" + "a" * 100 for i in range(650)]
    files = {f"pkg/{name}.py": f"import ast\nast.parse(text)\nfrom . import {names[i-1]}\n"
             for i, name in enumerate(names)}
    init_git_repo(repo, {"settings.toml": "enabled = true"})
    for start in range(0, len(names), 100):
        commit_files(repo, "add peers", dict(list(files.items())[start:start + 100]))
    args = ["review", "repo-health", "--repo", str(repo), "--out", str(out), "--json"]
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
    with monkeypatch.context() as serial:
        serial.setattr(os, "cpu_count", lambda: 1)
        serial_out = tmp_path / "serial"
        assert topology.repo_health(repo, out_dir=serial_out) == data
        assert (serial_out / "repo-health.json").read_bytes() == raw
        assert (serial_out / "details.json").read_bytes() == detail
    assert cli.main(args) == 2 and (out / "repo-health.json").read_bytes() == raw
    with pytest.raises(ValueError, match="already exists"):
        topology.repo_health(repo, "missing-ref", out_dir=out)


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
    ({"src/lib.rs": "#[cfg(test)] mod tests {}", "src/core.cpp": ""}, "unavailable", 2, 1),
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


@pytest.mark.parametrize(("peer", "status"), [(False, "unavailable"), (True, "partial")])
def test_compaction_counts_tracked_python_test_symlink_once(tmp_path, peer, status):
    repo = tmp_path / "repo"
    base = init_git_repo(repo)
    oid = packet_git(repo, "hash-object", "-w", "--stdin", input=b"../model.py").decode().strip()
    packet_git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},tests/test_link.py")
    head = commit_files(repo, "link", {"test_peer.py": "def test_ok(): assert True"}) if peer else packet_commit(repo, "link")
    index = build_compaction_index(repo, base, head)
    hints = index["test_hygiene"]
    assert hints["status"] == status and hints["limitations"] == ["non-regular"]
    assert (hints["eligible_paths"], hints["analyzed_paths"], hints["omitted_paths"]) == (1 + peer, int(peer), 1)
    assert any("tests/test_link.py" in reason and "120000" in reason for reason in index["limitations"])


@pytest.mark.parametrize(("before", "after"), [
    ("if :\n", "if :\n# appended\n"),
    ("x = \\\n1\n", "x = \\\n# interrupt\n1\n"),
    ("x = \\\n# interrupt\n1\n", "x = \\\n1\n"),
])
def test_comment_edits_validate_both_test_endpoints_across_advisories(tmp_path, before, after):
    repo, directory = tmp_path / "repo", tmp_path / "packet"
    base = init_git_repo(repo, {"test_bad.py": before})
    head = commit_files(repo, "comment", {"test_bad.py": after})
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Review the edit.", encoding="utf-8")
    result = packets.prepare(repo, repository_id="demo", base=base, head=head, requirements=requirements,
                             destination=directory)
    report = hotspots.analyze_review_packet(packets.read(directory)["packet"])
    request = identity.CaptureRequest(instance="root/develop", agent_run_id="a" * 32, round_num=1,
        baseline_head=base, round_start_head=base, evidence_drop_dir=None, expected_identity=identity.workspace_identity(repo))
    receipt, _ = capture.capture_round_evidence(tmp_path / "run", repo, request)
    for row in (result, report, receipt["change_metrics"]["round"], build_compaction_index(repo, base, head)):
        hints = row["test_hygiene"]
        assert hints["status"] == "error" and hints["limitations"] == ["syntax-error"]
        assert hints["eligible_paths"] == hints["omitted_paths"] == 1 and hints["analyzed_paths"] == 0


def test_compaction_discloses_invalid_material_on_either_endpoint(tmp_path):
    repo = tmp_path / "repo"
    before = init_git_repo(repo, {"test_a.py": "if :"})
    after = commit_files(repo, "fix", {"test_a.py": "def test_ok(): assert True"})
    (repo / "test_a.py").write_bytes(bytes([255]))
    subprocess.run(["git", "add", "test_a.py"], cwd=repo, check=True)
    bad = commit_files(repo, "invalid", {"other.py": ""})
    large = commit_files(repo, "oversized", {"test_a.py": " " * (1024 * 1024 + 1)})
    for start, end, reasons in [(before, after, ["syntax-error"]), (after, bad, ["invalid-source"]),
                                (before, large, ["syntax-error", "unavailable-source"])]:
        hints = build_compaction_index(repo, start, end)["test_hygiene"]
        assert hints["status"] == "error" and hints["limitations"] == reasons
        assert hints["analyzed_paths"] == 0 and hints["omitted_paths"] == 1


@pytest.mark.skipif(os.name != "posix", reason="Raw non-UTF-8 Git paths require a byte-oriented filesystem")
def test_inventory_and_history_keep_escaped_path_and_raw_byte_distinct(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {os.fsdecode(bytes([255]) + b".py"): "x = 1", r"\xff.py": "y = 2"})
    data = topology.repo_health(repo, churn_days=1)
    assert data["counts"]["files"] == data["coverage"]["analyzed_paths"] == 2
    assert {item["path"] for item in data["churn_hotspots"]} == {r"\xff.py", r"\\xff.py"}


def test_tokenizer_keeps_source_warnings_out_of_audit_stderr():
    source = r"x = '\{'"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", SyntaxWarning)
        assert module_shape._sloc(source) == 1
    assert not [w for w in caught if issubclass(w.category, SyntaxWarning)]


@pytest.mark.parametrize("path", ["typing.py", "typing/__init__.py", "src/typing.py", "src/typing/__init__.py"])
@pytest.mark.parametrize("added", [True, False], ids=["introduced", "removed"])
def test_first_party_typing_on_one_endpoint_only(tmp_path, path, added):
    repo = tmp_path / "repo"
    typing = {path: "TYPE_CHECKING = True\n"}
    use = "from typing import TYPE_CHECKING as tc\nif tc: from q.b import {name}\n"
    base = init_git_repo(repo, {"p/a.py": use.format(name="old"), "q/b.py": "def old(): pass\n",
                                **({} if added else typing)})
    if not added:
        subprocess.run(["git", "rm", "-q", "--", path], cwd=repo, check=True)
    head = commit_files(repo, "change guard resolution", {
        "p/a.py": use.format(name="new"), "q/b.py": "import p.a\ndef old(): pass\ndef new(): pass\n",
        **(typing if added else {}),
    })
    index = build_compaction_index(repo, base, head, limits={"max_files": 1})
    symbols = {s["name"]: s for s in index["symbols"]}
    assert symbols["old"]["diff_provenance"] == ("preexisting_base" if added else "orphaned_by_diff")
    assert symbols["new"]["callers"] == (["p/a.py"] if added else [])
    assert any(s["cycle_edges"] for s in index["slices"]) == added
    assert bool(topology.repo_health(repo)["dependency_components"]["module"]) == added


@pytest.mark.parametrize("handler", ["except", "except*"])
def test_agreeing_try_aliases_survive_and_handler_target_is_deleted(tmp_path, handler):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": f"""from ast import parse as read, parse as caught
try:
    from ast import parse as read
{handler} type(caught("1")) as caught:
    from ast import parse as caught
    read("2")
{handler} ValueError:
    from ast import parse as read
finally:
    read("3")
    caught("4")
"""})
    scatter = topology.repo_health(repo)["primitive_scatter"]["ast_parse"]
    assert scatter["sites"] == ["use.py:4"] and scatter["occurrences"] == 3


@pytest.mark.parametrize("handler", ["except", "except*"])
def test_handler_considers_alias_conflicts_before_a_later_reimport(tmp_path, handler):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": f"""from ast import parse as read, parse as peer
try:
    read = dict
    risky()
    from ast import parse as read
{handler} ValueError:
    read("not-ast")
    peer("1")
else:
    read("2")
"""})
    scatter = topology.repo_health(repo)["primitive_scatter"]["ast_parse"]
    assert scatter["sites"] == ["use.py:8"] and scatter["occurrences"] == 2


def test_mangled_aliases_match_lexical_class_and_parameters_across_nested_scopes(tmp_path):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"use.py": """from ast import parse as _C__parse, parse as __other
class __C:
    from ast import parse as __read
    _C__read("1")
    def run(self):
        __parse("2")
        __other("ignored")
        def nested():
            __parse("3")
        return lambda: __parse("4")
    def mask(self, __parse):
        _C__parse("ignored")
    def local(self):
        from ast import parse as __parse
        _C__parse("5")
        _C__parse = int
        __parse("ignored")
    class Inner:
        __parse("ignored")
    def __use(self, __row):
        a, b, c = _C__row
    def pack(self):
        self.__use((1, 2, 3))
"""})
    report = topology.repo_health(repo)
    scatter = report["primitive_scatter"]["ast_parse"]
    assert scatter["sites"] == ["use.py:4"] and scatter["occurrences"] == 5
    row, = report["parameter_bundles"]
    assert (row["param"], row["unpack_line"], row["caller_pack"]) == ("_C__row", 21, "use.py:23")
