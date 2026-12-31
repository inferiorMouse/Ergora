"""Load a declarative host-owned counterfactual provider spec outside workspace_dir."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from ergora.autopilot.coordination.engine import CounterfactualProvider
from ergora.improvement import template_forge_compare as forge_compare
from ergora.improvement import template_forge_eval as forge
from ergora.storage import assets
from ergora.storage.state import State

_MAX_SPEC_BYTES = 1 << 20
_SPEC_FIELDS = frozenset({
    "schema_version",
    "key_file",
    "arms",
    "manifest",
    "observations",
    "archive",
    "deps_dir",
    "timeout_seconds",
})


def _resolve_external_path(raw: str | Path, *, base: Path, workspace: Path | None, label: str) -> Path:
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = base / candidate
    if ".." in candidate.parts:
        raise ValueError(f"{label} must not contain parent traversal segments")
    absolute = candidate.absolute()
    try:
        resolved = absolute.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"{label} does not exist: {candidate}") from error
    if absolute != resolved:
        raise ValueError(f"{label} cannot traverse or target a symbolic link")
    if workspace is not None and resolved.is_relative_to(workspace):
        raise ValueError(f"{label} must stay strictly outside workspace_dir")
    return resolved


def _read_external_regular(path: Path, *, limit: int, label: str) -> bytes:
    try:
        raw, info = assets.read_regular_with_stat(path, max_bytes=limit, reject_symlink_ancestors=True)
    except (OSError, ValueError, RuntimeError) as error:
        raise ValueError(f"{label} must be a regular file without symbolic links") from error
    if info.st_nlink != 1 or len(raw) != info.st_size:
        raise ValueError(f"{label} must be a stable regular file without hard links")
    return raw


def _parse_spec(spec_path: Path, *, workspace: Path | None) -> dict[str, Any]:
    resolved_spec = _resolve_external_path(
        spec_path, base=Path.cwd(), workspace=workspace, label="--counterfactual-provider",
    )
    raw = _read_external_regular(resolved_spec, limit=_MAX_SPEC_BYTES, label="--counterfactual-provider")
    doc = assets.parse_json(raw.decode("utf-8"), "counterfactual provider spec", finite=True, bounded=True)
    if not isinstance(doc, dict):
        raise ValueError("--counterfactual-provider spec must contain a JSON object")
    extra = set(doc) - _SPEC_FIELDS
    if extra:
        raise ValueError(f"Unsupported counterfactual provider spec fields: {', '.join(sorted(extra))}")
    if doc.get("schema_version", 1) != 1:
        raise ValueError("Unsupported counterfactual provider schema_version (expected 1)")
    base = resolved_spec.parent

    raw_key = doc.get("key_file")
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValueError("Counterfactual provider spec requires 'key_file'")
    key_path = _resolve_external_path(raw_key, base=base, workspace=workspace, label="counterfactual key_file")
    key = _read_external_regular(key_path, limit=forge_compare.TRUST_KEY_MAX_BYTES, label="counterfactual key_file")
    forge.validate_host_key(key)

    raw_arms = doc.get("arms")
    if not isinstance(raw_arms, dict) or not raw_arms:
        raise ValueError("Counterfactual provider spec requires a non-empty 'arms' object")
    arm_paths: dict[str, Path] = {}
    for role, arm_raw in raw_arms.items():
        if not isinstance(role, str) or role not in forge_compare.COMPARISON_ROLES:
            raise ValueError(f"Unsupported counterfactual arm role {role!r}")
        if not isinstance(arm_raw, str) or not arm_raw.strip():
            raise ValueError(f"Counterfactual arm {role!r} requires a directory path")
        arm_dir = _resolve_external_path(arm_raw, base=base, workspace=workspace, label=f"counterfactual arm {role!r}")
        if not arm_dir.is_dir():
            raise ValueError(f"Counterfactual arm {role!r} must be a directory")
        arm_paths[role] = arm_dir

    has_obs = doc.get("observations") is not None
    has_archive = doc.get("archive") is not None
    if has_obs == has_archive:
        raise ValueError("Counterfactual provider spec requires exactly one of 'observations' or 'archive'")

    observations_path: Path | None = None
    archive_path: Path | None = None
    manifest_doc: dict[str, Any] | None = None
    raw_manifest = doc.get("manifest")
    if has_obs:
        raw_obs = doc["observations"]
        if not isinstance(raw_obs, str) or not raw_obs.strip():
            raise ValueError("Counterfactual provider 'observations' must be a file path")
        observations_path = _resolve_external_path(
            raw_obs, base=base, workspace=workspace, label="counterfactual observations",
        )
        raw_obs_bytes = _read_external_regular(
            observations_path, limit=assets.MAX_TREE_BYTES, label="counterfactual observations",
        )
        obs_doc = assets.parse_json(
            raw_obs_bytes.decode("utf-8"), "counterfactual observations", finite=True, bounded=True,
        )
        if not isinstance(obs_doc, dict):
            raise ValueError("Counterfactual observations file must contain a JSON object")

        if isinstance(raw_manifest, dict):
            manifest_doc = dict(raw_manifest)
        elif isinstance(raw_manifest, str) and raw_manifest.strip():
            manifest_path = _resolve_external_path(
                raw_manifest, base=base, workspace=workspace, label="counterfactual manifest",
            )
            raw_m = _read_external_regular(manifest_path, limit=assets.MAX_TREE_BYTES, label="counterfactual manifest")
            parsed_m = assets.parse_json(raw_m.decode("utf-8"), "counterfactual manifest", finite=True, bounded=True)
            if not isinstance(parsed_m, dict):
                raise ValueError("Counterfactual manifest file must contain a JSON object")
            manifest_doc = parsed_m
        else:
            raise ValueError("Counterfactual provider with 'observations' requires 'manifest' (object or file path)")

        expected_grader = forge_compare.observation_grader_sha256(observations_path)
        cases, repeats = forge_compare.validate_manifest_document(
            manifest_doc,
            arm_roles=arm_paths.keys(),
            require_subject_fields=False,
            expected_grader_sha256=expected_grader,
        )
        forge_compare.validate_observations_document(
            obs_doc, expected_arms=arm_paths.keys(), expected_cases=cases, repeats=repeats,
        )
    else:
        if raw_manifest is not None:
            raise ValueError("Counterfactual provider with 'archive' derives its manifest from the signed archive")
        raw_archive = doc["archive"]
        if not isinstance(raw_archive, str) or not raw_archive.strip():
            raise ValueError("Counterfactual provider 'archive' must be a file path")
        archive_path = _resolve_external_path(raw_archive, base=base, workspace=workspace, label="counterfactual archive")
        archive_bytes = _read_external_regular(
            archive_path, limit=assets.MAX_TREE_BYTES, label="counterfactual archive",
        )
        archive_manifest = forge_compare.manifest_from_archive(archive_bytes, key=key)
        if set(arm_paths) != set(archive_manifest.arms):
            raise ValueError(
                f"Counterfactual arm roles {sorted(arm_paths)} do not match archive arms {sorted(archive_manifest.arms)}"
            )

    deps_dir: Path | None = None
    if doc.get("deps_dir") is not None:
        raw_deps = doc["deps_dir"]
        if not isinstance(raw_deps, str) or not raw_deps.strip():
            raise ValueError("Counterfactual provider 'deps_dir' must be a directory path")
        deps_dir = _resolve_external_path(raw_deps, base=base, workspace=workspace, label="counterfactual deps_dir")
        if not deps_dir.is_dir():
            raise ValueError("Counterfactual provider 'deps_dir' must be a directory")

    timeout = doc.get("timeout_seconds", 30.0)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise ValueError("Counterfactual provider 'timeout_seconds' must be a positive number")

    return {
        "key": key,
        "arms": arm_paths,
        "manifest_doc": manifest_doc,
        "observations_path": observations_path,
        "archive_path": archive_path,
        "deps_dir": deps_dir,
        "timeout": float(timeout),
    }


def validate_spec(spec_path: Path, *, workspace_dir: Path | None = None) -> None:
    """Validate a declarative counterfactual provider spec without running any grader or side effects."""
    workspace = workspace_dir.resolve(strict=True) if workspace_dir is not None and workspace_dir.exists() else None
    _parse_spec(spec_path, workspace=workspace)


def load(spec_path: Path, admission: dict[str, Any], *, state: State | None = None) -> CounterfactualProvider:
    """Build a host-owned CounterfactualProvider from a declarative JSON spec outside workspace_dir."""
    raw_ws = admission.get("workspace_dir")
    if not isinstance(raw_ws, str) or not raw_ws:
        raise ValueError("--counterfactual-provider requires an admitted workspace_dir")
    workspace = Path(raw_ws)
    if not workspace.is_absolute() or not workspace.is_dir() or workspace.resolve(strict=True) != workspace:
        raise ValueError("Invalid admitted counterfactual workspace_dir")
    parsed = _parse_spec(spec_path, workspace=workspace)
    key: bytes = parsed["key"]
    arm_paths: dict[str, Path] = parsed["arms"]
    manifest_doc: dict[str, Any] | None = parsed["manifest_doc"]
    observations_path: Path | None = parsed["observations_path"]
    archive_path: Path | None = parsed["archive_path"]
    deps_dir: Path | None = parsed["deps_dir"]
    timeout: float = parsed["timeout"]

    def provide(subject: dict[str, Any]) -> forge_compare.ManagedHostComparison:
        work_base = Path(tempfile.mkdtemp(prefix="ergora-cf-"))
        try:
            if archive_path is not None:
                archive_bytes = _read_external_regular(
                    archive_path, limit=assets.MAX_TREE_BYTES, label="counterfactual archive",
                )
                manifest = forge_compare.manifest_from_archive(archive_bytes, key=key)
                if set(arm_paths) != set(manifest.arms):
                    raise ValueError(
                        f"Counterfactual arm roles {sorted(arm_paths)} do not match archive arms {sorted(manifest.arms)}"
                    )
                arm_grants = {role: dict(pin["grant"]) for role, pin in manifest.arms.items()}
                arm_runtime_configs = {
                    role: dict(pin["runtime_config"])
                    for role, pin in manifest.arms.items()
                    if isinstance(pin.get("runtime_config"), dict)
                }
                staged_arms, _ = forge_compare.stage_arms(
                    arm_paths,
                    work_base / "arms",
                    grant=dict(manifest.grant),
                    arm_grants=arm_grants,
                    arm_runtime_configs=arm_runtime_configs or None,
                    deps_dir=deps_dir,
                    state=state,
                )
                return forge_compare.ManagedHostComparison(
                    manifest, staged_arms, key, archive=archive_bytes, cleanup_dir=work_base,
                )

            if observations_path is None or manifest_doc is None:
                raise ValueError("Counterfactual provider requires manifest and observations")
            explicit_grant = manifest_doc.get("grant")
            if explicit_grant is not None and not isinstance(explicit_grant, dict):
                raise ValueError("Counterfactual manifest 'grant' must be a JSON object")
            arm_runtime_configs = forge_compare.extract_arm_runtime_configs(manifest_doc, arm_paths.keys())
            staged_arms, effective_grant = forge_compare.stage_arms(
                arm_paths,
                work_base / "arms",
                grant=explicit_grant,
                arm_runtime_configs=arm_runtime_configs,
                deps_dir=deps_dir,
                state=state,
            )
            cases, repeats = forge_compare.validate_manifest_document(
                manifest_doc, arm_roles=staged_arms.keys(), require_subject_fields=False,
            )
            runner = forge_compare.build_observation_runner(
                observations_path,
                work_base / "logs",
                timeout=timeout,
                expected_arms=staged_arms.keys(),
                expected_cases=cases,
                repeats=repeats,
            )
            manifest = forge_compare.build_comparison_manifest(
                manifest_doc,
                staged_arms,
                grant=effective_grant,
                grader_sha256=runner.grader_sha256(),
                subject_overrides=subject,
            )
            return forge_compare.ManagedHostComparison(
                manifest, staged_arms, key, runner=runner, cleanup_dir=work_base,
            )
        except BaseException as exc:
            try:
                shutil.rmtree(work_base)
            except FileNotFoundError:
                pass
            except Exception as cleanup_err:
                exc.add_note(f"Failed to remove counterfactual staging directory {work_base}: {cleanup_err}")
            raise

    return provide
