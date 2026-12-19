"""Load a host plugin from the bytes checked by its admission policy."""

import importlib.abc
import importlib.util
import os
import sys
import uuid
from pathlib import Path
from types import ModuleType


class _VerifiedSourceLoader(importlib.abc.SourceLoader):
    def __init__(self, path: Path, raw_bytes: bytes) -> None:
        self._path = str(path)
        self._raw_bytes = raw_bytes

    def get_filename(self, fullname: str) -> str:
        return self._path

    def get_data(self, path: bytes | str) -> bytes:
        if os.fsdecode(path) != self._path:
            raise OSError(f"Unexpected plugin data path: {path!r}")
        return self._raw_bytes


def load_verified_source(path: Path, source: bytes) -> ModuleType:
    """Never reopen the path or consult adjacent bytecode after validation."""
    name = "_ergora_plugin_" + uuid.uuid4().hex
    loader = _VerifiedSourceLoader(path, source)
    spec = importlib.util.spec_from_loader(name, loader)
    if spec is None:
        raise ValueError("Cannot load host plugin")
    module = importlib.util.module_from_spec(spec)
    # Dataclasses can consult the defining module while resolving annotations.
    sys.modules[name] = module
    try:
        loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module
