"""Shared local GPU pool and guard test helpers."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest

from ergora._paths import IMPORT_ROOT
from ergora.runtime import budget_clock
from ergora.runtime.gpu import gpu_pool as local_gpu_pool

_OWNER = Path(__file__).resolve().parent / "local_gpu_owner.py"


def _configuration(tmp_path: Path, count: int = 4) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "legacy").mkdir(exist_ok=True)
    return {
        "schema_version": 1,
        "kind": "local-gpu-pool-config",
        "pool_id": "cpu-fixture",
        "coordination_directory": str(tmp_path / "p"),
        "legacy_sentinel": str(tmp_path / "legacy" / "active.json"),
        "device_uuids": [f"GPU-fixture-{index}" for index in range(count)],
        "mode": "trusted-cooperating-local",
    }


def _inventory(configuration: dict) -> list[dict]:
    return [
        {
            "index": index,
            "uuid": identifier,
            "compute_pids": [],
            "graphics_pids": [],
            "memory": {"available": False, "error": "FixtureMemoryUnavailable"},
        }
        for index, identifier in enumerate(configuration["device_uuids"])
    ]


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _start_session(tmp_path: Path, configuration: dict, *, recover=None, setup: str = ""):
    """The injected provider is explicit Python code, never selected by product config."""
    config_path, inventory_path = tmp_path / "config.json", tmp_path / "fake-inventory.json"
    _write(config_path, configuration)
    if not inventory_path.exists():
        _write(inventory_path, _inventory(configuration))
    script = (
        "import json,sys;from pathlib import Path;from ergora.runtime.gpu import gpu_pool as local_gpu_pool\n"
        "configuration=json.loads(Path(sys.argv[1]).read_text())\n"
        "inventory_path=Path(sys.argv[2])\n"
        + setup
        + "\nresult=local_gpu_pool.session(configuration, "
        + repr(recover)
        + ", inventory_provider=lambda:json.loads(inventory_path.read_text()))\n"
        "print(json.dumps(result),flush=True)\n"
    )
    environment = dict(os.environ)
    package_root = str(IMPORT_ROOT)
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, environment.get("PYTHONPATH")]))
    return subprocess.Popen(
        [sys.executable, "-c", script, str(config_path), str(inventory_path)],
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _ready(configuration: dict, child, timeout: float = 5):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        if child.poll() is not None:
            stdout, stderr = child.communicate()
            pytest.fail(f"CPU session exited before readiness ({child.returncode}): {stdout}\n{stderr}")
        try:
            pool = local_gpu_pool.LocalGpuPool.connect(configuration)
            pool.inspect()
            return pool
        except (ValueError, OSError) as error:
            last_error = error
        time.sleep(0.02)
    pytest.fail(f"CPU session did not become ready: {last_error}")


def _stop_session(child, pool=None) -> None:
    if child.poll() is None and pool is not None:
        with suppress(ValueError, OSError, subprocess.TimeoutExpired):
            pool.close()
            child.wait(timeout=2)
    if child.poll() is None:
        child.terminate()
    child.communicate(timeout=5)


@contextmanager
def fake_pool(tmp_path: Path, *, count: int = 4, _setup: str = ""):
    """Yield (public pool client, config, owned CPU process), with fake NVML rows."""
    with tempfile.TemporaryDirectory(prefix="ergora-gpu-", dir="/tmp") as directory:
        configuration = _configuration(tmp_path, count)
        configuration["coordination_directory"] = directory
        child = _start_session(tmp_path, configuration, setup=_setup)
        pool = None
        try:
            pool = _ready(configuration, child)
            yield pool, configuration, child
        finally:
            _stop_session(child, pool)


@contextmanager
def _after_record_read(monkeypatch, path: Path, callback):
    """Schedule once after complete descriptor read, before its final fstat."""
    original = os.fdopen
    fired = False

    class RecordRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def read(self, *args):
            nonlocal fired
            raw = self.stream.read(*args)
            if not fired:
                fired = True
                callback(raw)
            return raw

    def fdopen(descriptor, *args, **kwargs):
        target = Path("/proc/self/fd", str(descriptor)).readlink()
        stream = original(descriptor, *args, **kwargs)
        return RecordRead(stream) if target == path else stream

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", fdopen)
        yield
    assert fired, "The selected record was not read"


def _ref(path: Path, *, semantic: bool = False) -> dict:
    raw = path.read_bytes()
    return {
        "root": str(path.parent),
        "relative_path": path.name,
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "semantic_sha256": local_gpu_pool._sha(local_gpu_pool._decode(raw)) if semantic else None,
    }


def _save(path: Path, value: dict) -> dict:
    local_gpu_pool._publish(path, value)
    return _ref(path, semantic=True)


def _setup(directory: Path, configuration: dict, uuids: list[str], code: str, *, wall: int = 15, reserve: int = 3):
    directory.mkdir()
    payload = directory / "payload.py"
    payload.write_text(code, encoding="utf-8")
    sources = [_ref(_OWNER), _ref(payload)]
    guard_sources = [_ref(path) for path in local_gpu_pool.GUARD_SOURCES]
    config = _save(directory / "task-config.json", {"fixture": "original-task"})
    environment = {"PATH": os.defpath, "PYTHONUTF8": "1", "CUDA_VISIBLE_DEVICES": ",".join(uuids)}
    command = {"argv": [sys.executable, str(payload)], "cwd": str(directory), "env": environment}
    operation = uuid.uuid4().hex
    clock = budget_clock.authorize(wall)
    intent = _save(
        directory / "intent.json",
        {
            "schema_version": 1,
            "kind": "local-gpu-fixture-intent",
            "scope": "fixture-only",
            "operation_id": operation,
            "command_sha256": local_gpu_pool._sha(command),
            "ordered_device_uuids": uuids,
            "source_refs": sources,
            "config_ref": config,
            "guard_source_refs": guard_sources,
            "source_sha256": local_gpu_pool._sha(sources),
            "config_sha256": config["semantic_sha256"],
        },
    )
    authorization = _save(
        directory / "authorization.json",
        {
            "schema_version": 1,
            "kind": "local-gpu-fixture-authorization",
            "scope": "fixture-only",
            "operation_id": operation,
            "intent_ref": intent,
            "command_sha256": local_gpu_pool._sha(command),
            "clock": clock,
            "wall_seconds": wall,
            "cleanup_reserve_seconds": reserve,
        },
    )
    attempt = _save(
        directory / "attempt.json",
        {
            "schema_version": 1,
            "kind": "local-gpu-fixture-attempt",
            "scope": "fixture-only",
            "operation_id": operation,
            "attempt_id": uuid.uuid4().hex,
            "intent_ref": intent,
            "authorization_ref": authorization,
        },
    )
    value = {
        "schema_version": 1,
        "pool_config": configuration,
        "origin": {
            "kind": "supervised-command",
            "operation_id": operation,
            "attempt_ref": attempt,
            "source_sha256": local_gpu_pool._sha(sources),
            "config_sha256": config["semantic_sha256"],
            "authorization_ref": authorization,
            "clock": clock,
            "wall_seconds": wall,
            "cleanup_reserve_seconds": reserve,
        },
        "command": command,
        "device_uuids": uuids,
        "source_refs": sources,
        "config_ref": config,
        "guard_source_refs": guard_sources,
        "intent_ref": intent,
    }
    _save(directory / "setup.json", value)
    return directory / "setup.json", value


@contextmanager
def _owner(setup: Path, *, transport_fault: str | None = None):
    command = [sys.executable, str(_OWNER), "--input", str(setup)]
    if transport_fault is not None:
        script = '''import importlib.util,json,sys,time
from pathlib import Path
from ergora.runtime.gpu import gpu_guard as guard
from ergora.runtime.gpu import gpu_pool as pool
spec=importlib.util.spec_from_file_location('original_fixture_owner',sys.argv[1])
fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
setup=Path(sys.argv[2]);fault=sys.argv[3];value=json.loads(setup.read_text())
original=guard._wire;phase=None;fired=False
def wire(connection,deadline,*,value=None):
 global phase,fired
 if value is None:
  message=original(connection,deadline)
  if fault=='drop-resource-ack' and message.get('type')=='SUBMIT_ACK':
   setup.with_name('ack-lost').touch()
   raise EOFError('Controlled loss of the original guard acknowledgment')
  if message.get('type')=='CHECK':
   phase=message['body']['phase']
   if not fired and phase=='prelaunch' and fault in ('prelaunch-stop','prelaunch-deadline'):
    fired=True;setup.with_name('fault-observed').touch()
    if fault=='prelaunch-stop':setup.with_name('stop.requested').touch()
    else:
     while pool._remaining(globals()['value']['origin'])>0:time.sleep(.005)
  return message
 if (not fired and value.get('type')=='DECISION' and phase=='running'
     and setup.with_name('started').exists() and fault in ('wrong-nonce','timeout')):
  fired=True;setup.with_name('fault-observed').touch()
  if fault=='wrong-nonce':value={**value,'owner_nonce':'0'*32}
  else:time.sleep(1.25)
 return original(connection,deadline,value=value)
guard._wire=wire
if fault == 'delayed-resource-submit':
 original_request = pool.LocalGpuPool.request
 def deferred_request(instance, request):
  time.sleep(1.1)
  return original_request(instance, request)
 pool.LocalGpuPool.request = deferred_request
if fault == 'stop-after-resource-grant':
 original_request = pool.LocalGpuPool.request
 def held_grant(instance, request):
  result = original_request(instance, request)
  if result['status']!='granted':
   raise ValueError('Expected the original reserved resource before response hold')
  setup.with_name('grant-received').touch()
  while not setup.with_name('release-grant-response').exists():time.sleep(.01)
  raise TimeoutError('Controlled loss of the original resource request reply after grant')
 pool.LocalGpuPool.request = held_grant
if fault == 'stop-before-resource-send':
 original_request = pool.LocalGpuPool.request
 def held_send(instance, request):
  setup.with_name('submit-ack-observed').touch()
  while not setup.with_name('release-original-send').exists():time.sleep(.01)
  return original_request(instance, request)
 pool.LocalGpuPool.request = held_send
raise SystemExit(fixture.main(['--input',str(setup)]))
'''
        command = [sys.executable, "-c", script, str(_OWNER), str(setup), transport_fault]
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        try:
            child.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=5)


def _result(child) -> dict:
    stdout, stderr = child.communicate(timeout=20)
    assert child.returncode == 0, stdout + stderr
    result = json.loads(stdout)
    assert "error" not in result, result
    return result


def _until(predicate, *, timeout: float = 8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("Original process boundary was not observed before timeout")
