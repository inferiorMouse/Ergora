"""Check descriptor limits and permission recovery during workspace removal."""

import os

import pytest

from ergora.autopilot.workspace.execution import cleanup as ws_cleanup
from ergora.storage import cleanup


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions and descriptor limits")
@pytest.mark.parametrize(("depth", "prefix", "fd_limit"), [(60, "d", None), (150, "x", 8)],
                         ids=["inaccessible-directories", "limited-descriptors"])
def test_cleanup_deep_materialization(tmp_path, monkeypatch, depth, prefix, fd_limit):
    root = tmp_path / "mat-deep"
    leaf = root.joinpath(*(f"{prefix}{idx}" for idx in range(depth)))
    leaf.mkdir(parents=True)
    if fd_limit is None:
        (leaf / "leaf.txt").write_bytes(b"data")
        leaf.chmod(0)
        (root / "d0").chmod(0)
    else:
        (leaf / "end.txt").write_bytes(b"ok")
        monkeypatch.setattr(cleanup, "MAX_OPEN_CLEANUP_FDS", fd_limit)
    st = root.lstat()
    assert ws_cleanup._remove_materialized_dir_at(tmp_path, root.name, expected_dev=st.st_dev, expected_ino=st.st_ino)
    assert not root.exists()
