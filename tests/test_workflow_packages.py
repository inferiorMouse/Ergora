import base64
import errno
import hashlib
import json
import os
import shutil
import socket
import stat
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fixtures.workflow_support import child, definition, grant, write_bundle

from ergora.definitions import agents, packages, workflows
from ergora.definitions.bundles import DefinitionLibrary
from ergora.interfaces.cli import main
from ergora.storage import assets
from ergora.storage.assets import canonical_json_bytes, digest_tree, inventory_tree
from ergora.storage.state import State


@pytest.fixture
def reports(tmp_path):
    state = State(tmp_path / "reports")
    first = workflows.install_preset(state, "evidence-report")["root"]
    alias = tmp_path / "alias"
    workflows.export(state, first["id"], first["version"], alias)
    path = alias / "workflow.json"
    doc = json.loads(path.read_bytes())
    doc["id"] = "second-evidence-report"
    path.write_bytes(canonical_json_bytes(doc))
    imported = workflows.import_bundle(state, alias)
    other = {"kind": "workflow", "id": doc["id"], "version": doc["version"], "digest": imported["digest"]}
    author = doc["nodes"][0]["ref"]
    agent_dir = tmp_path / "second-author"
    agents.export(state, author["id"], author["version"], agent_dir)
    agent_json = agent_dir / "agent.json"
    agent = json.loads(agent_json.read_bytes())
    agent["id"] = "second-author"
    agent_json.write_bytes(canonical_json_bytes(agent))
    author.update(id=agent["id"], digest=agents.import_bundle(state, agent_dir)["digest"])
    doc["id"] = "other-report"
    path.write_bytes(canonical_json_bytes(doc))
    second = {**other, "id": doc["id"], "digest": workflows.import_bundle(state, alias)["digest"]}
    nodes = [child("evidence", first), child("other-evidence", other), child("optimization", second)]
    root = definition("paired-reports", [
        *nodes, {"id": "gather", "join": "all", "depends_on": [node["id"] for node in nodes]},
    ])
    workflows.import_bundle(state, write_bundle(tmp_path / "paired", root))
    manifest = tmp_path / "manifest"
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant(), manifest)
    lock = tmp_path / "workflow-lock.json"
    packages.write_lock(state.root, root["id"], root["version"], grant(), lock)
    return lock, manifest


def _zip_manifest(manifest, destination, *, member_comment=b""):
    with zipfile.ZipFile(destination, "w") as packed:
        for path in sorted(manifest.rglob("*")):
            member = zipfile.ZipInfo.from_file(path, path.relative_to(manifest).as_posix())
            member.comment = member_comment
            packed.writestr(member, b"" if path.is_dir() else path.read_bytes())
    return destination


def test_shipped_preset_lock_and_sync_without_a_database(tmp_path, capsys):
    home = tmp_path / "control"
    lock = tmp_path / "workflow-lock.json"
    command = ["--home", str(home), "workflow", "plumbing"]
    assert main([*command, "lock", "--preset", "evidence-report", "-o", str(lock)]) == 0
    capsys.readouterr()
    assert lock.is_file() and not home.exists()
    assert main([*command, "sync", str(lock), "--check"]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["status"] == "ready" and len(observed["missing"]) == 2 and not home.exists()
    assert main([*command, "sync", str(lock)]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert len(observed["installed"]) == 2 and observed["execution_authorized"] is False
    assert not (home / "ergora.sqlite3").exists()
    assert main([*command, "sync", str(lock)]) == 0
    assert json.loads(capsys.readouterr().out)["installed"] == []


@pytest.mark.parametrize("archive", [False, True])
def test_offline_report_closure_installs_exact_shared_dependencies(tmp_path, reports, archive, monkeypatch, capsys):
    lock, manifest = reports
    manifest_doc = workflows.inspect_manifest(manifest, material=True)
    expected = json.loads(lock.read_bytes())
    shared_tree = workflows._PRESETS / "skills" / "ergora-evidence-report"
    shared_digest, _ = digest_tree(shared_tree)
    agent_records = {
        item["ref"]["id"]: item for item in expected["packages"] if item["ref"]["kind"] == "agent"
    }
    assert agent_records.keys() == {"ergora-evidence-report-author", "second-author"}
    assert len(expected["packages"]) == 6
    for item in agent_records.values():
        shared, = (skill for skill in item["skills"] if skill["name"] == "ergora-evidence-report")
        assert shared["digest"] == shared_digest
        frozen_skill = (
            manifest / "assets" / "agent-definitions" / "objects" / item["ref"]["digest"]
            / "skills" / shared["name"]
        )
        assert inventory_tree(frozen_skill) == inventory_tree(shared_tree)
    authors = [item for item in manifest_doc["composition"]["instances"] if item["kind"] == "agent"]
    assert len(authors) == 3
    for author in authors:
        skill, = (item for item in author["resources"] if item["id"] == "ergora-evidence-report-skill")
        assert skill["digest"] == shared_digest
        assert {source["instance"] for source in skill["sources"]} == {author["path"]}

    grant_file = tmp_path / "grant.json"
    grant_file.write_bytes(canonical_json_bytes(expected["grant"]))
    cli_lock = tmp_path / "cli-lock.json"
    assert main([
        "--home", str(tmp_path / "reports"), "workflow", "plumbing", "lock", expected["root"]["id"], expected["root"]["version"],
        "--grant", str(grant_file), "-o", str(cli_lock),
    ]) == 0
    capsys.readouterr()
    assert cli_lock.read_bytes() == lock.read_bytes()

    def blocked_network(*args, **kwargs):
        pytest.fail("Offline workflow sync attempted a network connection")

    monkeypatch.setattr(socket, "create_connection", blocked_network)
    monkeypatch.setattr(workflows, "_PRESETS", tmp_path / "missing-catalog")
    shutil.rmtree(tmp_path / "reports")
    home = tmp_path / "cold"
    command = ["--home", str(home), "workflow", "plumbing", "sync", str(cli_lock)]
    assert main([*command, "--check"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "missing"
    assert not home.exists()
    source = _zip_manifest(manifest, tmp_path / "manifest.zip") if archive else manifest
    assert main([*command, "--source", str(source), "--check"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    assert not home.exists()
    assert main([*command, "--source", str(source)]) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["installed"] == [item["ref"] for item in expected["packages"]]
    assert installed["execution_authorized"] is False
    assert packages.sync(home, lock)["installed"] == []
    restored = workflows.preview(home, expected["root"]["id"], expected["root"]["version"], expected["grant"])
    assert restored["preview_sha256"] == expected["preview_sha256"]
    assert not (home / "ergora.sqlite3").exists()


def test_sync_rejects_changed_closure_and_source_before_publication(tmp_path, reports, monkeypatch):
    lock, manifest = reports
    bad_lock = tmp_path / "bad-lock.json"
    changed = json.loads(lock.read_bytes())
    changed["packages"][0]["ref"]["digest"] = "0" * 64
    bad_lock.write_bytes(canonical_json_bytes(changed))
    home = tmp_path / "untouched"
    with pytest.raises(ValueError, match="differ from the locked dependency closure"):
        packages.sync(home, bad_lock, source=manifest)
    assert not home.exists()

    original_import = DefinitionLibrary.import_bundle

    def change_before_import(library, source, *, expected_digest=None, **options):
        if expected_digest is not None:
            document = source / "agent.json"
            changed_agent = json.loads(document.read_bytes())
            changed_agent["description"] = "This package changed after the closure was verified."
            document.write_bytes(canonical_json_bytes(changed_agent))
        return original_import(library, source, expected_digest=expected_digest, **options)

    monkeypatch.setattr(DefinitionLibrary, "import_bundle", change_before_import)
    with pytest.raises(ValueError, match="expected package digest"):
        packages.sync(home, lock, source=manifest)
    assert not (home / "agent-definitions").exists()
    assert not (home / "workflow-definitions").exists()


@pytest.mark.parametrize("invalid", ["case-collision", "link", "executable", "windows-length"])
def test_sync_rejects_nonportable_local_archives(tmp_path, reports, invalid, monkeypatch):
    lock, _ = reports
    source = tmp_path / "invalid.zip"
    with zipfile.ZipFile(source, mode="w") as packed:
        if invalid == "case-collision":
            packed.writestr("assets/skill/SKILL.md", "one")
            packed.writestr("assets/Skill/guide.md", "two")
        elif invalid == "windows-length":
            monkeypatch.setattr(packages, "os", SimpleNamespace(name="nt"))
            packed.writestr(("directory-segment-is-long/" * 12) + "asset.txt", "fixture")
        else:
            entry = zipfile.ZipInfo("asset.txt")
            entry.create_system = 3
            entry.external_attr = ((stat.S_IFLNK | 0o644) if invalid == "link" else (stat.S_IFREG | 0o755)) << 16
            packed.writestr(entry, "local artifact")
    home = tmp_path / "untouched"
    with pytest.raises(ValueError, match="path collision|ordinary portable|platform limit"):
        packages.sync(home, lock, source=source)
    assert not home.exists()


@pytest.mark.parametrize("compression", [None, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_sync_cli_rejects_malformed_or_empty_zip_without_leaking_scratch(tmp_path, capsys, compression):
    home = tmp_path / "control"
    lock = tmp_path / "workflow-lock.json"
    source = tmp_path / "invalid.zip"
    packages.write_preset_lock("evidence-report", lock)
    with zipfile.ZipFile(source, "w") as archive:
        if compression is not None:
            archive.writestr("manifest.json", "{}" * 100, compress_type=compression)
            member = archive.getinfo("manifest.json")
    if compression is not None:
        raw = bytearray(source.read_bytes())
        name_bytes, extra_bytes = struct.unpack_from("<HH", raw, member.header_offset + 26)
        start = member.header_offset + 30 + name_bytes + extra_bytes
        end = start + member.compress_size
        if compression == zipfile.ZIP_LZMA:
            properties_bytes, = struct.unpack_from("<H", raw, start + 2)
            start += 4 + properties_bytes
        raw[start:end] = b"\xff" * (end - start)
        source.write_bytes(raw)

    assert main(["--home", str(home), "workflow", "plumbing", "sync", str(lock), "--source", str(source)]) == 2
    observed = capsys.readouterr()
    assert observed.out == ""
    assert observed.err.startswith("ERROR: Invalid workflow package ZIP archive")
    assert "Traceback" not in observed.err and "ergora-workflow-sync-" not in observed.err
    assert not home.exists()


def test_sync_cli_preserves_zip_extraction_write_failure(tmp_path, capsys, monkeypatch):
    home = tmp_path / "control"
    lock = tmp_path / "workflow-lock.json"
    source = tmp_path / "input.zip"
    packages.write_preset_lock("evidence-report", lock)
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("manifest.json", "{}")
    open_path = Path.open

    def fail_extract(path, mode="r", *args, **kwargs):
        if mode == "xb" and path.parent.name == "archive":
            raise OSError(errno.ENOSPC, "No space left on device")
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_extract)
    assert main(["--home", str(home), "workflow", "plumbing", "sync", str(lock), "--source", str(source)]) == 2
    observed = capsys.readouterr()
    assert observed.out == ""
    assert "No space left on device" in observed.err
    assert "Invalid workflow package ZIP archive" not in observed.err
    assert not home.exists()


def test_sync_rejects_empty_case_collisions_in_local_manifest(tmp_path, reports):
    lock, manifest = reports
    collision = manifest / "Assets"
    if collision.exists():
        pytest.skip("Requires a case-sensitive filesystem")
    collision.mkdir()
    home = tmp_path / "untouched"
    with pytest.raises(ValueError, match="case-insensitive path collision"):
        packages.sync(home, lock, source=manifest)
    assert not home.exists()


def test_sync_uses_the_preset_only_to_find_a_missing_source(tmp_path, reports):
    lock, manifest = reports
    document = json.loads(lock.read_bytes())
    document["preset"] = "no-longer-shipped"
    lock.write_bytes(canonical_json_bytes(document))

    home = tmp_path / "control"
    with pytest.raises(ValueError, match="Unknown bundled composition"):
        packages.sync(home, lock)
    assert not home.exists()
    assert packages.sync(home, lock, source=manifest)["status"] == "installed"
    assert packages.sync(home, lock, check=True)["status"] == "ready"


@pytest.mark.parametrize("archive", [False, True])
def test_sync_preserves_valid_manifest_bytes_and_empty_directories(tmp_path, reports, archive):
    lock, manifest = reports
    before = workflows.inspect_manifest(manifest, material=True)
    for filename in ("manifest.json", "composition.json"):
        path = manifest / filename
        path.write_bytes(json.dumps(json.loads(path.read_bytes()), indent=2).encode("utf-8") + b"\n")
    verified = workflows.inspect_manifest(manifest, material=True)
    assert verified["composition"] == before["composition"]
    assert verified["digest"] != before["digest"]

    agent = next((manifest / "assets" / "agent-definitions" / "objects").iterdir())
    (agent / "empty-materials").mkdir()
    relative_empty = (agent / "empty-materials").relative_to(manifest / "assets")
    source = _zip_manifest(manifest, tmp_path / "manifest.zip") if archive else manifest
    home = tmp_path / "control"
    assert packages.sync(home, lock, source=source, check=True)["status"] == "ready"
    assert not home.exists()
    installed = packages.sync(home, lock, source=source)
    expected = json.loads(lock.read_bytes())
    assert installed["installed"] == [item["ref"] for item in expected["packages"]]
    assert (home / relative_empty).is_dir()
    assert workflows.inspect_manifest(manifest)["digest"] == verified["digest"]


def test_sync_refuses_a_directory_manifest_changed_during_capture(tmp_path, reports, monkeypatch):
    lock, manifest = reports
    changed = manifest / "manifest.json"
    read_original = packages.read_regular_bytes

    def change_manifest(path, **options):
        if path == changed:
            changed.write_bytes(changed.read_bytes() + b" ")
        return read_original(path, **options)

    monkeypatch.setattr(packages, "read_regular_bytes", change_manifest)
    home = tmp_path / "control"
    with pytest.raises(ValueError, match="source changed during local assembly"):
        packages.sync(home, lock, source=manifest)
    assert not home.exists()


def test_sync_bounds_zip_container_and_expanded_content_separately(tmp_path, reports):
    lock, manifest = reports
    path = manifest / "manifest.json"
    current_bytes = sum(item.stat().st_size for item in manifest.rglob("*") if item.is_file())
    limit = 10_000_000
    with path.open("ab") as stream:
        stream.write(b" " * (limit - current_bytes))
    source = _zip_manifest(manifest, tmp_path / "manifest.zip")
    assert source.stat().st_size > limit
    home = tmp_path / "control"
    assert packages.sync(home, lock, source=manifest, check=True)["status"] == "ready"
    assert packages.sync(home, lock, source=source, check=True)["status"] == "ready"

    container = _zip_manifest(manifest, tmp_path / "large-container.zip", member_comment=b"x" * 60_000)
    assert container.stat().st_size > 11_000_000
    with pytest.raises(ValueError, match="File exceeds 11000000 byte limit"):
        packages.sync(home, lock, source=container, check=True)

    with path.open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="File exceeds .* byte limit"):
        packages.sync(home, lock, source=manifest, check=True)
    source = _zip_manifest(manifest, tmp_path / "too-much-content.zip")
    with pytest.raises(ValueError, match="archive exceeds 10 MB"):
        packages.sync(home, lock, source=source, check=True)
    assert not home.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink ancestor fixture")
@pytest.mark.parametrize("use_pinned", [True, False])
def test_inventory_tree_rejects_empty_and_nested_empty_directories_under_symlink_ancestor(
    tmp_path, monkeypatch, use_pinned
):
    root = tmp_path.resolve()
    real_root = root / "real"
    empty = real_root / "empty"
    nested = real_root / "outer" / "inner"
    empty.mkdir(parents=True)
    nested.mkdir(parents=True)
    linked = root / "linked"
    linked.symlink_to(real_root, target_is_directory=True)

    if not use_pinned:
        monkeypatch.setattr(assets, "_supports_pinned_open", lambda: False)

    assert inventory_tree(empty, reject_symlink_ancestors=True)[1:] == ({}, [])
    assert inventory_tree(real_root / "outer", reject_symlink_ancestors=True)[1:] == ({}, ["inner"])

    for candidate in (linked / "empty", linked / "outer", linked / "outer" / "inner"):
        with pytest.raises(ValueError, match="symlinks or reparse points"):
            inventory_tree(candidate, reject_symlink_ancestors=True)


@pytest.mark.skipif(not assets._supports_pinned_open(), reason="Requires descriptor-relative directory enumeration")
def test_inventory_tree_strict_derives_executable_bits_from_opened_fd(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "bundle"
    root.mkdir()
    script = root / "run.sh"
    body = b"#!/bin/sh\necho ok\n"
    script.write_bytes(body)
    script.chmod(0o644)

    real_open = os.open
    opened_files = []

    def chmod_before_open(path, flags, *, dir_fd=None):
        if path == script.name:
            assert dir_fd is not None and os.path.samestat(os.fstat(dir_fd), root.stat())
            opened_files.append(path)
            script.chmod(0o755)
        return real_open(path, flags, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", chmod_before_open)
    monkeypatch.setattr(assets, "_supports_pinned_open", lambda: True)
    _, files, _ = inventory_tree(root, reject_symlink_ancestors=True)
    assert opened_files == [script.name]
    assert files["run.sh"] == {
        "sha256": hashlib.sha256(body).hexdigest(),
        "executable_bits": 0o111,
    }


@pytest.mark.parametrize("limit", [4, 5])
def test_bounded_member_read_checks_growth_after_fstat(tmp_path, monkeypatch, limit):
    path = tmp_path / "member"
    path.write_bytes(b"a")
    fstat = os.fstat

    def grow(fd):
        details = fstat(fd)
        with path.open("ab") as stream:
            stream.write(b"bcde")
        return details

    monkeypatch.setattr(os, "fstat", grow)
    if limit == 4:
        with pytest.raises(ValueError, match="byte limit"):
            assets.read_regular_bytes(path, max_bytes=limit)
    else:
        assert assets.read_regular_bytes(path, max_bytes=limit) == b"abcde"


@pytest.mark.skipif(not assets._supports_pinned_open(), reason="Requires descriptor-relative directory enumeration")
@pytest.mark.parametrize(("target_name", "symlink"), [(".", False), ("nested", True), ("empty", False)])
def test_inventory_tree_pinned_enumeration_survives_directory_swap(tmp_path, monkeypatch, target_name, symlink):
    base = tmp_path.resolve()
    root = base / "bundle"
    (root / "empty").mkdir(parents=True)
    (root / "nested" / "inner").mkdir(parents=True)
    (root / "nested" / "inner" / "original").write_bytes(b"original")
    replacement = base / "replacement"
    (replacement / "extra").mkdir(parents=True)
    expected = inventory_tree(root, reject_symlink_ancestors=True)
    target = root / target_name
    target_stat = target.stat()
    real_listdir = os.listdir
    swapped = False

    def swap_before_listdir(path):
        nonlocal swapped
        matches = os.path.samestat(os.fstat(path), target_stat) if isinstance(path, int) else Path(path) == target
        if matches and not swapped:
            # A cross-parent move can invalidate an open empty directory on NFS.
            # Swap the entry in place to exercise pinning with a readable descriptor.
            target.rename(target.with_name("original"))
            if symlink:
                target.symlink_to(replacement, target_is_directory=True)
            else:
                replacement.rename(target)
            swapped = True
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", swap_before_listdir)
    monkeypatch.setattr(assets, "_supports_pinned_open", lambda: True)
    assert inventory_tree(root, reject_symlink_ancestors=True) == expected
    assert swapped


@pytest.mark.parametrize("target_name", [".", "nested"])
def test_inventory_tree_fallback_detects_directory_swap_during_enumeration(tmp_path, monkeypatch, target_name):
    base = tmp_path.resolve()
    root = base / "bundle"
    (root / "nested").mkdir(parents=True)
    target = root / target_name
    real_iterdir = Path.iterdir

    def swap_during_iterdir(path):
        if path == target:
            target.rename(base / "original")
            target.mkdir()
        yield from real_iterdir(path)

    monkeypatch.setattr(assets, "_supports_pinned_open", lambda: False)
    monkeypatch.setattr(Path, "iterdir", swap_during_iterdir)
    with pytest.raises(ValueError, match="directory identity changed during inventory"):
        inventory_tree(root, reject_symlink_ancestors=True)


@pytest.mark.skipif(not assets._supports_pinned_open(), reason="Requires descriptor-relative directory enumeration")
@pytest.mark.parametrize("failure", [None, "listdir", "fdopen", "file limit"])
def test_inventory_tree_closes_pinned_descriptors(tmp_path, monkeypatch, failure):
    root = tmp_path.resolve() / "bundle"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "data").write_bytes(b"data")
    nested_stat = nested.stat()
    real_open = os.open
    real_listdir = os.listdir
    opened = set()

    def track_open(*args, **kwargs):
        descriptor = real_open(*args, **kwargs)
        opened.add(descriptor)
        return descriptor

    def listdir(path):
        if failure == "listdir" and isinstance(path, int) and os.path.samestat(os.fstat(path), nested_stat):
            # A stale handle must close the inventory, never retry through a mutable path.
            raise OSError(errno.ESTALE, "listdir failed")
        return real_listdir(path)

    def fail_fdopen(*args, **kwargs):
        raise OSError("fdopen failed")

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(assets, "_supports_pinned_open", lambda: True)
    if failure == "file limit":
        monkeypatch.setattr(assets, "MAX_TREE_BYTES", 1)
        with pytest.raises(ValueError, match="File exceeds 1 byte limit: data"):
            inventory_tree(root, reject_symlink_ancestors=True)
    elif failure:
        if failure == "fdopen":
            monkeypatch.setattr(os, "fdopen", fail_fdopen)
        with pytest.raises(OSError, match=f"{failure} failed") as failed:
            inventory_tree(root, reject_symlink_ancestors=True)
        if failure == "listdir":
            assert failed.value.errno == errno.ESTALE
    else:
        assert list(inventory_tree(root, reject_symlink_ancestors=True)[1]) == ["nested/data"]

    assert opened
    for descriptor in opened:
        with pytest.raises(OSError) as error:
            os.fstat(descriptor)
        assert error.value.errno == errno.EBADF


@pytest.mark.parametrize("bad_bits", [0o4000, 0o2000, 0o1000, 0o066, -1, True, "0"])
def test_restore_manifest_rejects_invalid_executable_bits(tmp_path, monkeypatch, bad_bits):
    payload = base64.b64encode(b"{}").decode("ascii")
    snapshot = {
        "digest": "0" * 64,
        "files": {
            "manifest.json": {
                "content_base64": payload,
                "executable_bits": bad_bits,
            }
        },
    }
    destination = tmp_path / "restored"
    chmod_calls: list[int] = []
    real_chmod = Path.chmod

    def spy_chmod(self, mode, *args, **kwargs):
        chmod_calls.append(mode)
        return real_chmod(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", spy_chmod)
    with pytest.raises(ValueError, match="Invalid manifest executable bits"):
        workflows.restore_manifest(snapshot, destination)

    assert chmod_calls == []
    assert not destination.exists()
    assert not list(tmp_path.glob(".composition-restore-*"))
