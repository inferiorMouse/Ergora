"""Load an operator-selected measurement client after host workspace admission."""

import sys
from pathlib import Path
from typing import cast

from ergora.autopilot.coordination.engine import MeasurementProvider
from ergora.runtime.plugin_source import load_verified_source
from ergora.storage.assets import parse_json, read_regular_with_stat


def _external_bytes(path: Path, workspace: Path, limit: int) -> bytes:
    try:
        if not path.is_absolute() or path.is_relative_to(workspace) or path != path.resolve(strict=True):
            raise ValueError
        raw, info = read_regular_with_stat(path, max_bytes=limit, reject_symlink_ancestors=True)
    except (OSError, ValueError, RuntimeError):
        raise ValueError("Expected a regular measurement provider file outside workspace_dir without symlinks") from None
    if info.st_nlink != 1 or len(raw) != info.st_size:
        raise ValueError("Measurement provider files must be stable regular files without hard links")
    return raw


def _configuration(value: str, workspace: Path) -> dict:
    try:
        raw = value.encode() if value.lstrip().startswith("{") else _external_bytes(Path(value).absolute(), workspace, 65536)
        if len(raw) <= 65536:
            config = parse_json(raw.decode(), "provider configuration", finite=True, bounded=True)
            if isinstance(config, dict):
                return config
    except (OSError, ValueError, RecursionError):
        pass
    raise ValueError("--measurement-provider-config requires a JSON object or an external JSON file up to 65536 bytes")


def load(selector: str, configuration: str | None, admission: dict) -> MeasurementProvider:
    """Execute the checked bytes once. Never reopen source or use an adjacent bytecode cache."""
    filename, _, symbol = selector.rpartition(":")
    path = Path(filename)
    if not path.is_absolute() or path.suffix != ".py" or not symbol.isidentifier():
        raise ValueError("--measurement-provider requires an absolute PATH.py:SYMBOL")
    expected = admission.get("measurement_contract", {}).get("provider")
    if not admission.get("workspace_dir") or not expected or expected == "pinned_local_verifier":
        raise ValueError("--measurement-provider requires a workspace and an external measurement_contract.provider")
    workspace = Path(admission["workspace_dir"])
    if not workspace.is_absolute() or not workspace.is_dir() or workspace.resolve(strict=True) != workspace:
        raise ValueError("Invalid admitted measurement workspace_dir")
    if any(Path(entry).resolve().is_relative_to(workspace) for entry in sys.path):
        raise ValueError("Remove workspace_dir from the host Python import path before loading a measurement provider")
    source = _external_bytes(path, workspace, 1 << 20)
    args = () if configuration is None else (_configuration(configuration, workspace),)
    try:
        module = load_verified_source(path, source)
        client = vars(module)[symbol]
        if isinstance(client, type) or (callable(client) and not hasattr(client, "provider")):
            client = client(*args)
        elif args:
            raise ValueError("Configuration requires a provider factory")
        name = getattr(client, "provider", None)
        if (not isinstance(name, str) or name != expected
                or not all(callable(getattr(client, name, None)) for name in ("submit", "lookup", "cancel", "collect"))):
            raise ValueError("Invalid provider")
        return cast(MeasurementProvider, client)
    except (Exception, SystemExit):
        raise ValueError("Cannot load matching MeasurementProvider. Check the symbol, factory configuration, provider "
                         "name and callable submit, lookup, cancel and collect methods.") from None
