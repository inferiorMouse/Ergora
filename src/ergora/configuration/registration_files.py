"""Validate execution installations and inspect and publish registration files."""

import hashlib
import json
import re
from pathlib import Path

from ergora.storage import assets
from ergora.storage.assets import canonical_sha256, read_regular_bytes


def validate_installation(installation: Path) -> Path:
    root = installation.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Execution installation must be a directory")
    return root


def registration_paths(project_id: str) -> tuple[str, ...]:
    # Project ID is validated by the project owner before crossing this boundary.
    return (f"ergora/registrations/{project_id}.json", f"policies/{project_id}/scope.json",
            f"policies/{project_id}/execution.json", f"projects/{project_id}.json")


def registration_io(execution: dict, project_id: str, *, files: dict | None = None,
                    publish: bool = False, paths: list | None = None, scope: dict | None = None,
                    source_sha256: dict | None = None) -> dict:
    """Read or publish immutable registration projections under their selected config root."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", project_id):
        raise ValueError("Invalid project identifier")
    root = Path(execution["config_directory"]).resolve()
    if paths is not None:
        if scope is None:
            raise ValueError("Missing scope policy")
        for selected, limit, protected in ((paths, 300, False), (scope["protected_paths"], 4096, True)):
            for prefix in selected:
                assets.relative_input_path(prefix)
                if (len(prefix) > limit or any(c in "*?[]:" or ord(c) < 32 or ord(c) == 127 for c in prefix)
                        or (not protected and set(prefix.split("/")) & {".git", ".symphony", ".agent-control", ".agent-platform-private"})):
                    raise ValueError("Unsafe path in scope policy: " + prefix)

    def inspect(relative):
        path = assets.check_input_path(root / relative, root)
        try:
            raw = read_regular_bytes(path, max_bytes=1_048_576, reject_symlink_ancestors=True)
        except FileNotFoundError:
            return None
        return {"document": json.loads(raw.decode("utf-8")), "sha256": hashlib.sha256(raw).hexdigest()}

    observed = {relative: inspect(relative) for relative in registration_paths(project_id)}
    for relative, expected in (source_sha256 or {}).items():
        entry = observed[relative]
        if entry is None or entry["sha256"] != expected:
            raise ValueError(f"Legacy source bytes changed since the approved preview: {relative}")
    other_projects = []
    directory = assets.check_input_path(root / "projects", root)
    for path in sorted(directory.glob("*.json")):
        if path.name != project_id + ".json" and not path.name.endswith(".symphony.json"):
            other = inspect("projects/" + path.name)
            if other is not None:
                other_projects.append(other["document"])
    if files is not None:
        if set(files) != set(observed):
            raise ValueError("Registration must contain exactly the project, policies and ownership files")
        tracker = files[f"projects/{project_id}.json"]["tracker"]
        if any(project["tracker"] == tracker for project in other_projects):
            raise ValueError("Another reference project already owns this tracker")
        for relative, expected in files.items():
            current = observed[relative]
            if current is None:
                encoded = (json.dumps(expected, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
                if len(encoded) > 1_048_576:
                    raise ValueError(f"Registration file exceeds 1 MiB read limit: {relative}")
            elif canonical_sha256(current["document"]) != canonical_sha256(expected):
                raise ValueError(f"Immutable registration conflict: {relative}")
        if publish:
            # Ownership/policies first; make the runnable project visible last.
            for relative in registration_paths(project_id):
                assets.write_immutable_record(assets.check_input_path(root / relative, root), files[relative])
    return {"files": observed, "other_projects": other_projects}
