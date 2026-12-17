"""Repository-wide shared pytest fixtures.

Shared fixtures live here so test modules never import sibling `test_*` modules.
Domain-specific helper functions live under `tests/fixtures/*_support.py`.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures.agents_support import (
    make_native_correction_case,
    make_native_session_case,
)
from fixtures.issues_support import candidate_for, make_issue_source, make_remote_candidate, writer_for
from fixtures.registrations_support import (
    make_reference_installation,
    make_registration,
)
from fixtures.review_support import make_review_manifest
from fixtures.workflow_support import (
    make_base,
    make_converter,
    make_evidence,
)


@pytest.fixture(scope="session", autouse=True)
def isolated_codex_home(tmp_path_factory):
    """Keep workflow admission independent of the developer's Codex provider."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex-home")))
        yield


@pytest.fixture
def supported_headless_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise orchestration with the supported headless platform while retaining native launch gates.
    from ergora.agents.backend_adapters import headless

    if headless.sys.platform != "linux":
        monkeypatch.setattr(headless, "sys", SimpleNamespace(platform="linux"))


@pytest.fixture(scope="module")
def installation(tmp_path_factory) -> Path:
    return make_reference_installation(tmp_path_factory)


@pytest.fixture
def registration(tmp_path: Path, installation: Path):
    return make_registration(tmp_path, installation)


@pytest.fixture
def base(tmp_path: Path):
    return make_base(tmp_path)


@pytest.fixture
def evidence():
    return make_evidence()


@pytest.fixture
def converter(monkeypatch):
    return make_converter(monkeypatch)


@pytest.fixture
def source(tmp_path: Path):
    yield from make_issue_source(tmp_path)


@pytest.fixture(params=["github", "gitlab"])
def writer(source, monkeypatch, request):
    return writer_for(source, monkeypatch, request.param)


@pytest.fixture
def candidate(writer, monkeypatch):
    return candidate_for(writer, monkeypatch)


@pytest.fixture
def remote(candidate, monkeypatch):
    return make_remote_candidate(candidate, monkeypatch)


@pytest.fixture
def native_session_case(tmp_path: Path, monkeypatch):
    return make_native_session_case(tmp_path, monkeypatch)


@pytest.fixture
def native_correction_case(native_session_case):
    return make_native_correction_case(native_session_case)


@pytest.fixture
def review_manifest(tmp_path: Path):
    return make_review_manifest(tmp_path)


@pytest.fixture
def source_interpreter(tmp_path) -> Path:
    """Stage this checkout for isolated Python commands that ignore PYTHONPATH."""
    import os
    import shutil
    import site
    import sys
    import sysconfig
    import venv

    from ergora._paths import IMPORT_ROOT

    interpreter = tmp_path / "interpreter"
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(interpreter)
    packages = Path(sysconfig.get_path("purelib", scheme="venv", vars={"base": str(interpreter)}))
    shutil.copytree(IMPORT_ROOT / "ergora", packages / "ergora", ignore=shutil.ignore_patterns("__pycache__"))
    # A worktree venv can itself load the SDK from another site-packages via a .pth file.
    dependencies = dict.fromkeys([*site.getsitepackages(), *(p for p in sys.path if Path(p).name == "site-packages")])
    (packages / "dependencies.pth").write_text("\n".join(dependencies) + "\n", encoding="utf-8", newline="\n")
    return interpreter / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


@pytest.fixture
def source_task_mcp(source_interpreter: Path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "executable", str(source_interpreter))
    return source_interpreter.parent.parent


@pytest.fixture
def landlocked_task_mcp(source_task_mcp, monkeypatch):
    """Grant the isolated child read access to the staged Python installation."""
    from ergora.runtime import landlock

    build = landlock.build_policy

    def with_interpreter(mode, *, extra_readonly_paths, **options):
        return build(mode, extra_readonly_paths=[*extra_readonly_paths, source_task_mcp], **options)

    monkeypatch.setattr(landlock, "build_policy", with_interpreter)
