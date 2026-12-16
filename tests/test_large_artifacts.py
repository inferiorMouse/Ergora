"""Content, sidecar, and grant identities for external artifacts."""

import hashlib
import json
import os
import sys
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fixtures.workflow_support import sha
from jsonschema import Draft202012Validator

import ergora.storage.artifacts as artifacts
from ergora._paths import DATA_ROOT
from ergora.storage import assets
from ergora.storage.artifacts import (
    DEFAULT_ARTIFACT_BLOCK_BYTES,
    ArtifactStore,
    LocalReadOnlyArtifactStore,
    handle_digest,
)

STORE: ArtifactStore = LocalReadOnlyArtifactStore()


def register(root, name="source", **options):
    return STORE.register(root, name, block_table_dir=root / "tables", media_type="application/octet-stream",
                          provenance={"source": "test"}, **options)


def verify(root, handle, *, full=False):
    STORE.verify(handle, grant_root=root, block_table_dir=root / "tables", verify_all_blocks=full)


def read(root, handle, offset, max_bytes):
    return STORE.read_slice(handle, grant_root=root, block_table_dir=root / "tables", offset=offset, max_bytes=max_bytes)


def test_large_sparse_artifact_identity_and_cross_block_reads(tmp_path):
    size = 128 * 1024 * 1024
    block = DEFAULT_ARTIFACT_BLOCK_BYTES
    path = tmp_path / "trace"
    with path.open("wb") as stream:
        stream.truncate(size)
        for position, sentinel in ((0, b"start"), (size // 2 - 3, b"middle"), (size - 3, b"end")):
            stream.seek(position)
            stream.write(sentinel)

    tracemalloc.start()
    try:
        handle = register(tmp_path, "trace")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 8 * block
    assert handle["size_bytes"] == size and handle["block_bytes"] == block
    assert len(json.dumps(handle).encode()) < 2048
    assert handle_digest(handle) == sha(handle)

    expected_hashes = bytearray()
    whole = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(block):
            whole.update(chunk)
            expected_hashes.extend(hashlib.sha256(chunk).digest())
    assert handle["sha256"] == whole.hexdigest()
    assert (tmp_path / "tables" / (whole.hexdigest() + ".blocks")).read_bytes() == expected_hashes
    assert handle["block_table_sha256"] == hashlib.sha256(expected_hashes).hexdigest()
    verify(tmp_path, handle)
    verify(tmp_path, handle, full=True)
    assert read(tmp_path, handle, 0, 5) == b"start"
    assert read(tmp_path, handle, size // 2 - 5, 10) == b"\0\0middle\0\0"
    assert read(tmp_path, handle, size - 4, 20) == b"\0end"


def test_block_size_ceiling_applies_before_registration_and_page_reads(tmp_path):
    limit = 16 * 1024 * 1024
    with pytest.raises(ValueError, match="block_bytes"):
        register(tmp_path, block_bytes=limit + 1)
    assert not (tmp_path / "tables").exists()
    (tmp_path / "source").write_bytes(b"bytes")
    handle = register(tmp_path, block_bytes=limit)
    assert read(tmp_path, handle, 0, 65_536) == b"bytes"

    invalid = {**handle, "block_bytes": limit + 1}
    schema = json.loads((DATA_ROOT / "schemas/artifact-handle.json").read_bytes())
    assert not Draft202012Validator(schema).is_valid(invalid)
    with pytest.raises(ValueError, match="block_bytes"):
        read(tmp_path, invalid, 0, 65_536)
    with pytest.raises(ValueError, match="block_bytes"), artifacts.VerifiedBlockFile(
            tmp_path, "missing", limit + 1).open():
        pytest.fail("An oversized block layout opened the source")


def test_mutated_bytes_anywhere_in_a_touched_block_are_rejected(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"abcdefghijklmn")
    handle = register(tmp_path, block_bytes=4)
    with source.open("r+b") as stream:
        stream.seek(6)
        stream.write(b"x")
    assert read(tmp_path, handle, 0, 4) == b"abcd"
    with pytest.raises(ValueError, match="block changed"):
        read(tmp_path, handle, 3, 2)
    with pytest.raises(ValueError, match="changed"):
        verify(tmp_path, handle, full=True)
    source.write_bytes(b"abcd")
    with pytest.raises(ValueError, match="size changed"):
        verify(tmp_path, handle)
    with pytest.raises(ValueError, match="size changed"):
        read(tmp_path, handle, 0, 0)


@pytest.mark.parametrize("locator", ["../source", "folder/../source", "/source", "C:source", "dir\\source"])
def test_artifact_locator_is_confined(tmp_path, locator):
    (tmp_path / "source").touch()
    handle = register(tmp_path)
    with pytest.raises(ValueError):
        register(tmp_path, locator)
    with pytest.raises(ValueError):
        read(tmp_path, {**handle, "locator": locator}, 0, 1)


def _make_symlink(selected, destination):
    try:
        selected.symlink_to(destination, target_is_directory=destination.is_dir())
    except OSError as error:
        if sys.platform == "win32" and error.winerror == 1314:
            pytest.skip("Creating a symlink requires a Windows symlink grant")
        raise


@pytest.mark.parametrize("replace", ["file", "parent", "sidecar", "tables"])
def test_symlink_rejected_even_if_target_has_original_bytes(tmp_path, replace):
    root = tmp_path / "grant"
    (root / "traces").mkdir(parents=True)
    source = root / "traces/source"
    source.write_bytes(b"data")
    handle = register(root, "traces/source")
    table = next((root / "tables").glob("*.blocks"))
    selected = {"file": source, "parent": source.parent, "sidecar": table, "tables": table.parent}[replace]
    destination = tmp_path / "relocated"
    selected.rename(destination)
    _make_symlink(selected, destination)
    with pytest.raises((ValueError, OSError)):
        read(root, handle, 0, 1)
    with pytest.raises((ValueError, OSError)):
        register(root, "traces/source")


def test_sealed_artifact_requires_readonly_on_every_open(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"sealed")
    source.chmod(0o644)
    with pytest.raises(ValueError, match="writable"):
        register(tmp_path, sealed_readonly=True)
    source.chmod(0o444)
    try:
        handle = register(tmp_path, sealed_readonly=True)
        verify(tmp_path, handle, full=True)
        assert read(tmp_path, handle, 1, 3) == b"eal"
    finally:
        source.chmod(0o644)
    with pytest.raises(ValueError, match="writable"):
        read(tmp_path, handle, 0, 1)
    with pytest.raises(ValueError, match="writable"):
        verify(tmp_path, handle)


@pytest.mark.parametrize("change", ["digest", "truncate", "extra"])
def test_whole_packed_table_authenticated_for_each_slice(tmp_path, change):
    (tmp_path / "source").write_bytes(b"abcdefghijkl")
    handle = register(tmp_path, block_bytes=4)
    table = next((tmp_path / "tables").glob("*.blocks"))
    raw = table.read_bytes()
    table.write_bytes({"digest": bytes([raw[0] ^ 1]) + raw[1:], "truncate": raw[:-1], "extra": raw + raw[:32]}[change])
    with pytest.raises(ValueError, match="block table"):
        read(tmp_path, handle, 8, 2)
    with pytest.raises(ValueError, match="block table"):
        verify(tmp_path, handle)


def test_derived_index_chain_binds_each_source_and_verifies_nested_data(tmp_path):
    for name in ("source", "index", "summary"):
        (tmp_path / name).write_bytes(name.encode())

    def derived(name, child):
        return {"source_sha256": hashlib.sha256(name.encode()).hexdigest(),
                "indexer_id": "summary", "indexer_version": "1", "index_handle": child}

    summary = register(tmp_path, "summary")
    index = register(tmp_path, "index", derived_index=derived("index", summary))
    with pytest.raises(ValueError, match="source_sha256"):
        register(tmp_path, derived_index=derived("index", index))
    assert {p.name for p in (tmp_path / "tables").iterdir()} - {".publish.lock"} == {
        item["sha256"] + ".blocks" for item in (index, summary)
    }

    handle = register(tmp_path, derived_index=derived("source", index))
    verify(tmp_path, handle, full=True)
    assert read(tmp_path, handle, 0, 6) == b"source"
    index["derived_index"]["source_sha256"] = "f" * 64
    invalid = {**handle, "derived_index": derived("source", index)}
    with pytest.raises(ValueError, match="source_sha256"):
        verify(tmp_path, invalid)
    index["derived_index"]["source_sha256"] = hashlib.sha256(b"index").hexdigest()
    (tmp_path / "summary").write_bytes(b"SUMMARY")
    with pytest.raises(ValueError, match="changed"):
        verify(tmp_path, handle, full=True)


def test_empty_artifact_and_slice_bounds(tmp_path):
    (tmp_path / "source").touch()
    handle = register(tmp_path)
    empty = hashlib.sha256(b"").hexdigest()
    assert handle["sha256"] == handle["block_table_sha256"] == empty
    assert (tmp_path / "tables" / (empty + ".blocks")).read_bytes() == b""
    verify(tmp_path, handle, full=True)
    assert read(tmp_path, handle, 0, 20) == read(tmp_path, handle, 0, 0) == b""
    for offset, length in ((1, 0), (-1, 1), (0, -1), (False, 1), (0, 1.5)):
        with pytest.raises(ValueError, match="bounds"):
            read(tmp_path, handle, offset, length)


def test_registration_retries_preserve_published_table_and_handle(tmp_path):
    (tmp_path / "source").write_bytes(b"123456789")
    with ThreadPoolExecutor(2) as pool:
        handles = list(pool.map(lambda _: register(tmp_path, block_bytes=3), range(4)))
    assert all(handle == handles[0] for handle in handles)
    with pytest.raises(ValueError, match="block table"):
        register(tmp_path, block_bytes=4)
    verify(tmp_path, handles[0], full=True)
    assert {p.name for p in (tmp_path / "tables").iterdir()} - {".publish.lock"} == {handles[0]["sha256"] + ".blocks"}


@pytest.mark.parametrize(("field", "value"), [
    ("store", "shared_fs"), ("sha256", "../table"), ("block_bytes", 0), ("size_bytes", 0.0),
    ("derived_index", {}), ("media_type", ""), ("sealed_readonly", 1),
])
def test_invalid_or_unsupported_handles_rejected_at_read_boundary(tmp_path, field, value):
    (tmp_path / "source").touch()
    handle = register(tmp_path)
    with pytest.raises(ValueError):
        read(tmp_path, {**handle, field: value}, 0, 0)


@pytest.mark.skipif(sys.platform != "linux", reason="Uses Linux descriptor reads")
def test_read_uses_authenticated_table_bytes_after_sidecar_changes(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"original")
    handle = register(tmp_path)
    table = next((tmp_path / "tables").glob("*.blocks"))
    original = os.pread

    def changed(fd, count, offset):
        source.write_bytes(b"replaced")
        table.write_bytes(hashlib.sha256(b"replaced").digest())
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", changed)
    with pytest.raises(ValueError, match="block changed"):
        read(tmp_path, handle, 0, 1)


@pytest.mark.skipif(sys.platform != "linux", reason="Uses Linux descriptor reads")
def test_size_drift_during_registration_leaves_no_partial_table(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.write_bytes(b"original")
    original = os.pread

    def grew(fd, count, offset):
        with source.open("ab") as writer:
            writer.write(b"x")
        return original(fd, count, offset)

    monkeypatch.setattr(os, "pread", grew)
    with pytest.raises(ValueError, match="size changed"):
        register(tmp_path)
    assert not list((tmp_path / "tables").iterdir())


def test_registration_memory_does_not_grow_with_the_block_table(tmp_path):
    source = tmp_path / "source"

    def peak_bytes(size):
        source.write_bytes(b"x" * size)
        tracemalloc.start()
        try:
            register(tmp_path, block_bytes=1)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small = peak_bytes(64)
    # Packed hashes alone take 2 MiB. Hold filesystem buffers constant across both registrations.
    assert peak_bytes(65536) < small + 512 * 1024


@pytest.mark.skipif(sys.platform != "linux", reason="Uses a FIFO")
def test_registration_rejects_a_special_file(tmp_path):
    os.mkfifo(tmp_path / "source")
    with pytest.raises(ValueError, match="ordinary files"):
        register(tmp_path)
    assert not list((tmp_path / "tables").iterdir())


def test_registration_checks_the_published_table_before_returning(tmp_path, monkeypatch):
    (tmp_path / "source").write_bytes(b"data")
    publisher = "publish_exclusive_file" if sys.platform == "win32" else "publish_exclusive_at"
    publish = getattr(artifacts, publisher)

    def publish_changed(*args):
        publish(*args)
        (tmp_path / "tables" / args[-1]).write_bytes(b"x" * 32)

    monkeypatch.setattr(artifacts, publisher, publish_changed)
    with pytest.raises(ValueError, match="block table digest"):
        register(tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX fallback publication")
def test_interrupted_table_link_recovers_only_with_matching_journal(tmp_path, monkeypatch):
    (tmp_path / "source").write_bytes(b"data")
    unlink = os.unlink

    def interrupt_unlink(path, **kwargs):
        if str(path).startswith(".pending-") and os.stat(path, **kwargs).st_nlink == 2:
            raise InterruptedError("lost publisher")
        unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(assets, "_linux_renameat2_noreplace", lambda *a, **kw: False)
        patch.setattr(assets, "_darwin_renameatx_noreplace", lambda *a, **kw: False)
        patch.setattr(os, "unlink", interrupt_unlink)
        with pytest.raises(InterruptedError, match="lost publisher"):
            register(tmp_path)
    table, = (tmp_path / "tables").glob("*.blocks")
    assert table.stat().st_nlink == 2
    with assets.without_publication_recovery(), pytest.raises(ValueError, match="without hard links"):
        register(tmp_path)
    assert table.stat().st_nlink == 2
    journal, = table.parent.glob(".pending-j-*")
    saved = journal.rename(tmp_path / "saved-journal")
    with pytest.raises(ValueError, match="without hard links"):
        register(tmp_path)
    assert table.stat().st_nlink == 2
    saved.rename(journal)
    handle = register(tmp_path)
    assert table.stat().st_nlink == 1
    verify(tmp_path, handle, full=True)


def test_handle_schema_supports_future_stores_and_portable_locators(tmp_path):
    (tmp_path / "source").touch()
    handle = register(tmp_path)
    schema = json.loads((DATA_ROOT / "schemas/artifact-handle.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    assert validator.is_valid({**handle, "store": "s3", "locator": "traces/console.log"})
    for locator in ("../source", "source/", "a//b", "C:source", "log/NuL.txt", "Aux /child", "COM1"):
        assert not validator.is_valid({**handle, "locator": locator})


@pytest.mark.skipif(sys.platform != "linux", reason="Linux isolation probe and read-only modes")
def test_blackbox_streams_frozen_input_and_recovers_original_output(tmp_path, monkeypatch):
    import time
    from pathlib import Path
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool
    from ergora.runtime.jobs.contract import resource_name

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "seed").write_bytes(b"0123456789abcdef")
    state = SimpleNamespace(root=tmp_path, project=lambda _: {"revision": 2, "repo": str(repo)})
    monkeypatch.setenv("TEST_OMITTED", "hidden")
    monkeypatch.setenv("TEST_ALLOWED", "selected")
    code = """import os
from pathlib import Path
assert 'TEST_OMITTED' not in os.environ and os.environ['TEST_ALLOWED'] == 'selected'
assert Path.cwd() == Path(os.environ['ERGORA_OUTPUT_DIR'])
chunk = (Path(os.environ['ERGORA_INPUT_DIR']) / 'seed').read_bytes() * 65536
with open('payload.bin', 'wb') as out:
    for i in range(17):
        out.write(chunk)
"""
    req = {"kind": "blackbox_node/v1", "command": [sys.executable, "-I", "-c", code], "timeout_seconds": 15,
           "executable_sha256": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
           "env_allowlist": ["TEST_ALLOWED"], "trusted_host_command": True, "isolation": "isolated_env",
           "inputs": [{"rel_path": "seed", "sha256": hashlib.sha256((repo / "seed").read_bytes()).hexdigest()}],
           "declared_outputs": [{"name": "trace", "rel_path": "payload.bin", "media_type": "application/octet-stream",
                                 "max_bytes": 17 << 20}]}
    op = "c" * 32
    identity = {"project": "sample", "project_revision": 2, "operation_id": op,
                "intent": job_tool.prepare("local", state, "sample", 2, req)}
    folder = state.root / "graph-jobs" / op
    publish = job_tool.write_immutable_record

    def interrupt(path, value):
        if path == folder / "terminal.json":
            raise OSError("Lost publication")
        publish(path, value)

    with monkeypatch.context() as m:
        m.setattr(job_tool, "write_immutable_record", interrupt)
        with pytest.raises(OSError, match="Lost publication"):
            job_tool.run(state, identity, 15, lambda: False, deadline=time.monotonic() + 15)
    (folder / resource_name(op, "job") / "declared-outputs" / "payload.bin").unlink()
    cold = SimpleNamespace(root=tmp_path, project=state.project)
    output = job_tool.reconcile(cold, identity, req)["result"]
    assert output == job_tool.observe(cold, identity, req)["result"]
    assert output["authority"] == json.loads((folder / "submit-attempt.json").read_bytes())["authority"] == "official"
    assert output["effective_isolation"] == "isolated_env" and output["confinement_enforced"] is False
    assert not output["artifacts"]["stdout.txt"]["text"] and (folder / "output.json").stat().st_size < 8192
    handle = output["artifact_handles"]["trace"]
    assert handle["size_bytes"] == 17 << 20 and handle["provenance"]["job_uid"] == output["handle"]["uid"]
    root, tables = job_tool.artifact_grant_paths(cold, output["handle"])
    assert STORE.read_slice(handle, grant_root=root, block_table_dir=tables, offset=(1 << 20) - 1, max_bytes=3) == b"f01"
    path = root / handle["locator"]
    path.chmod(0o644)
    with path.open("r+b") as stream:
        stream.write(b"bad")
    path.chmod(0o444)
    with pytest.raises(ValueError, match="changed"):
        job_tool.reconcile(cold, identity, req)


@pytest.mark.parametrize("fault", ["traversal", "oversize", "symlink", "parent_link", "executable", "input"])
def test_blackbox_rejects_escaped_changed_and_oversize_files(tmp_path, fault):
    import time
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "file").write_bytes(b"data")
    state = SimpleNamespace(root=tmp_path, project=lambda _: {"revision": 1, "repo": str(repo)})
    code = "from pathlib import Path; Path('out').write_bytes(b'large')"
    if fault in ("symlink", "parent_link"):
        probe = tmp_path / "link"
        _make_symlink(probe, repo if fault == "parent_link" else repo / "file")
        probe.unlink()
    if fault == "symlink":
        code = f"from pathlib import Path; Path('out').symlink_to({str(repo / 'file')!r})"
    if fault == "parent_link":
        code = f"from pathlib import Path; Path('out').symlink_to({str(repo)!r}, target_is_directory=True)"
    name = {"traversal": "../file", "parent_link": "out/file"}.get(fault, "out")
    req = {"command": [sys.executable, "-c", code], "timeout_seconds": 10, "declared_outputs": [
        {"name": "out", "rel_path": name, "media_type": "text/plain", "max_bytes": 4}]}
    req.update(executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
               isolation="isolated_env", trusted_host_command=True)
    if fault == "oversize":
        req["command"][-1] += "; Path('first').touch()"
        req["declared_outputs"].insert(0, {"name": "first", "rel_path": "first", "media_type": "text/plain", "max_bytes": 0})
    if fault == "executable":
        req["executable_sha256"] = "f" * 64
    if fault == "input":
        req["inputs"] = [{"rel_path": "file", "sha256": "f" * 64}]
    with pytest.raises((ValueError, OSError)):
        identity = {"operation_id": "b" * 32, "project": "sample", "project_revision": 1,
                    "intent": job_tool.prepare("local", state, "sample", 1, req)}
        job_tool.run(state, identity, 10, lambda: False, deadline=time.monotonic() + 10)
    assert not list(tmp_path.rglob("terminal.json")) and not list(tmp_path.rglob("*.blocks"))
    if fault == "oversize":
        published, = tmp_path.rglob("published")
        assert list(published.iterdir()) == []


def test_consumer_stages_only_its_frozen_producer_output(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    from ergora.agents.tools import job_tool

    state = SimpleNamespace(root=tmp_path, project=lambda _: {"revision": 1, "repo": str(tmp_path)})
    def run(op, req):
        req.update(executable_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
                   isolation="isolated_env", trusted_host_command=True)
        identity = {"project": "sample", "project_revision": 1, "operation_id": op,
                    "intent": job_tool.prepare("local", state, "sample", 1, req)}
        terminal = job_tool.run(state, identity, 10, lambda: False, deadline=time.monotonic() + 10)
        return job_tool.result(state, terminal)

    original = "1"*32
    data = b"selected"
    source = {"command": [sys.executable, "-c", "from pathlib import Path;Path('first').write_bytes(b'selected');Path('second').touch()"],
              "timeout_seconds": 10, "declared_outputs": [
                  {"name": key, "rel_path": key, "media_type": "text/plain", "max_bytes": 16} for key in ("first", "second")]}
    run(original, source)
    scanned = []
    verify_handle = LocalReadOnlyArtifactStore.verify
    def record_verify(self, handle, **kwargs):
        scanned.append((handle["locator"], kwargs.get("verify_all_blocks", False)))
        return verify_handle(self, handle, **kwargs)
    monkeypatch.setattr(LocalReadOnlyArtifactStore, "verify", record_verify)
    req = {"command": [sys.executable, "-c", "import os,pathlib;print((pathlib.Path(os.environ['ERGORA_INPUT_DIR'])/'input').read_text())"],
           "timeout_seconds": 10, "inputs": [{"operation_id": original, "name": "first", "rel_path": "input",
                                             "sha256": hashlib.sha256(data).hexdigest()}]}
    output = run("2"*32, req)
    assert output["artifacts"]["stdout.txt"]["text"].strip().encode() == data
    assert scanned == [("first", False)]
