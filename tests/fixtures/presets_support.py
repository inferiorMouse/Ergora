"""Shared preset publication helpers for tests."""

from __future__ import annotations

from pathlib import Path

from fixtures.workflow_support import definition, write_bundle

import ergora.definitions.workflows as workflows
from ergora.storage.state import State


def _selected_engineering_review(state):
    installed = workflows.install_preset(state, "engineering-review")
    base = installed["root"]
    return installed, workflows.get(state, base["id"], base["version"])


def install_fixed_check_reviewer(state: State, directory: Path) -> dict:
    _, engineering = _selected_engineering_review(state)
    correctness = next(node for node in engineering["definition"]["nodes"] if node["id"] == "correctness")
    review = {**correctness, "id": "review"}
    workflow = definition("fixed-check-reviewer", [review, {"id": "gather", "join": "all", "depends_on": ["review"]}])
    return workflows.import_bundle(state, write_bundle(directory / workflow["id"], workflow))
