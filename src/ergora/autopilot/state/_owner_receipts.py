"""Bounded coordinator receipts for owner-backed Autopilot runs."""

from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

from ergora.autopilot.policy import _control_flow
from ergora.autopilot.policy._types import StartOptions
from ergora.autopilot.policy.profiles import FINAL_ACCEPT_GATE
from ergora.autopilot.state import _records
from ergora.autopilot.state._rounds import report_leaves, resolve_round_history
from ergora.definitions.workflows import has_owner_manifest_marker
from ergora.graph.kernel import RoundPlan
from ergora.runtime import budget_clock
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
)

_SHA256 = re.compile(r"[a-f0-9]{64}")
_MAX_STEP_BYTES = 131_072
_MAX_HISTORY_STEPS = 4096
_MAX_HISTORY_BYTES = 16 * 1024 * 1024
_STOP_STEPS = 2  # One stopping transition and one stopped transition.


def clock_domain() -> dict[str, Any]:
    """Identify the Linux clock used by original owner-backed leaf deadlines."""
    if sys.platform != "linux":
        raise ValueError("Autopilot owner receipts require a verifiable Linux boot and monotonic clock domain")
    try:
        boot, _ = budget_clock.read_clock()
        namespace = Path("/proc/self/ns/time").stat()
        with Path("/proc/self/timens_offsets").open(encoding="ascii") as source:
            rows = [line.split() for line in source.read(1024).splitlines()]
        offsets = [row for row in rows if row and row[0] == "monotonic"]
        if not boot or len(offsets) != 1 or len(offsets[0]) != 3:
            raise ValueError("Missing Linux clock identity")
        offset = [int(value) for value in offsets[0][1:]]
        if not 0 <= offset[1] < 1_000_000_000:
            raise ValueError("Invalid Linux monotonic offset")
    except (OSError, ValueError) as error:
        raise ValueError("Autopilot owner receipts require a verifiable Linux boot and monotonic clock domain") from error
    return {"boot_id": boot, "time_namespace": [namespace.st_dev, namespace.st_ino], "monotonic_offset": offset}


def _check_storage_directory(path: Path, label: str) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise ValueError(
            f"OWNER_STORAGE_UNREADABLE [{label}] Restore directory access or select an accessible private Ergora home."
        ) from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"OWNER_STORAGE_LINK [{label}] Select an Ergora home with no symlinks in its storage path.")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"OWNER_STORAGE_NOT_DIRECTORY [{label}] Select an Ergora home with ordinary directories.")
    if label == "ancestor":
        return
    if info.st_uid != os.geteuid():
        raise ValueError(f"OWNER_STORAGE_WRONG_OWNER [{label}] Select a private Ergora home owned by the current user.")
    if info.st_mode & 0o022:
        raise ValueError(
            f"OWNER_STORAGE_WRITABLE [{label}] Remove group and other write access (for example chmod 700) "
            "or select a private Ergora home."
        )


def admission_clock(home: Path) -> dict[str, Any]:
    if sys.platform != "linux":
        raise ValueError("OWNER_PLATFORM_UNSUPPORTED [clock] Run Autopilot owner receipts on Linux or WSL2.")
    try:
        clock = clock_domain()
    except (OSError, ValueError, AttributeError):
        raise ValueError(
            "OWNER_CLOCK_UNAVAILABLE [clock] Run Autopilot owner receipts with a readable Linux boot and monotonic clock."
        ) from None
    for parent in reversed(home.parents):
        _check_storage_directory(parent, "ancestor")
    for label in ("home", "autopilot", "autopilot/runs"):
        selected = home if label == "home" else home / label
        _check_storage_directory(selected, label)
    return clock

def require_manual_final(gate: dict[str, str] | None) -> None:
    if gate != {"mode": "human", "when": "after"}:
        raise ValueError("Owner receipts require manual final acceptance after all leaves")


def admit(home: Path, config: dict, leaves: list[dict], options: StartOptions, modes: dict) -> dict[str, Any] | None:
    """Admit the resolved Autopilot DAG and effective checkpoint policy before allocating a run."""
    if not options.owner_receipts:
        return None
    if options.leaf_runner is not None or options.clock is not None:
        raise ValueError("Owner receipts require the native runner and clock")
    require_manual_final(config["checkpoints"].get(FINAL_ACCEPT_GATE))
    for leaf in leaves:
        if "capability" in leaf:
            continue
        mode = modes[leaf["path"]]
        if mode not in ("text-only", "task-mcp"):
            raise ValueError(f"Owner receipts require text-only or audited task-mcp for {leaf['path']}, got {mode}")
        if not leaf["readonly_safe"]:
            raise ValueError(f"Owner receipts require readonly-safe leaves. Leaf {leaf['path']} requires workspace authorization")
    return admission_clock(home)


def require_clock(expected: Any) -> None:
    if not isinstance(expected, dict) or clock_domain() != expected:
        raise ValueError("Original Autopilot clock domain changed; new dispatch is blocked")


def history(record: dict) -> list[dict[str, Any]]:
    receipts = record.get("owner_history")
    if (not isinstance(receipts, list) or not receipts or len(receipts) != record["fencing_epoch"]
            or any(not isinstance(step, dict) or not isinstance(step.get("original"), dict)
                   or type(step.get("round")) is not int for step in receipts)
            or receipts[0].get("change") != "opening" or receipts[0]["original"] != _opening_scope(record)):
        raise ValueError("Autopilot run requires its original owner receipts")
    _verify_rounds(receipts)
    return receipts


def _verify_rounds(receipts: list[dict[str, Any]]) -> None:
    expected = 1
    for index, step in enumerate(receipts):
        kind = step.get("change")
        if kind == "opening" and index != 0:
            raise ValueError("Autopilot owner history repeats its opening")
        if kind == "acceptance" and index != len(receipts) - 1:
            raise ValueError("Autopilot owner history continues after final acceptance")
        if kind == "revision":
            prior = step["original"].get("from_round")
            if type(prior) is not int or prior != expected:
                raise ValueError("Autopilot owner revision does not follow its original round")
            expected += 1
        if kind not in {"opening", "revision", "reservation", "acceptance", "progress"} or step["round"] != expected:
            raise ValueError("Autopilot owner step differs from its original round")


def _completed(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"node": path, "round": node["completed_round"], "agent_run_id": node["last_run_id"],
         "input_digest": node["last_input_digest"], "result_sha256": node["output_sha256"],
         **({"grant_sha256": node["grant_sha256"]} if "grant_sha256" in node else {})}
        for path, node in sorted(run["node_states"].items()) if node["status"] == "completed"
    ]


def _new_reservations(before: dict[str, Any], run: dict[str, Any]) -> list[dict[str, Any]]:
    existing = {item["agent_run_id"] for item in before["in_flight_leaves"]}
    return [item for item in run["in_flight_leaves"] if item["agent_run_id"] not in existing]


def _opening_scope(run: dict[str, Any]) -> dict[str, Any]:
    scope = {
        name: run[name] for name in ("project", "project_revision", "manifest_digest", "preview_sha256", "owner_clock")
    }
    scope.update(render_policy=run.get("render_policy"), projection_policy=run.get("projection_policy"))
    for key in ("revise_from", "revise_routes", "stop_on", "preset_leaf_projections"):
        if key in run.get("admission", {}):
            scope[key] = run["admission"][key]
    return scope


def _acceptance_original(run: dict[str, Any], checkpoint: Any) -> dict[str, Any]:
    checkpoints = run.get("checkpoints")
    if (
        not isinstance(checkpoint, dict) or checkpoint.get("kind") != "final_acceptance"
        or checkpoint.get("node") != FINAL_ACCEPT_GATE or checkpoint.get("phase") != "after"
        or not isinstance(checkpoints, dict) or checkpoints.get(FINAL_ACCEPT_GATE) != {"mode": "human", "when": "after"}
        or not isinstance(checkpoint.get("decision_id"), str) or not checkpoint["decision_id"].strip()
    ):
        raise ValueError("An owner-backed handoff requires its original manual acceptance checkpoint")
    decisions = run["decision_history"]
    if not decisions or decisions[-1].get("action") != "approve":
        raise ValueError("Autopilot owner acceptance differs from its original decision")
    if checkpoint.get("round") != run["round"] or any(
        decisions[-1].get(key) != checkpoint.get(key) for key in ("decision_id", "round", "node", "phase")
    ):
        raise ValueError("Autopilot owner acceptance differs from its original decision")
    picked = _completed(run)
    if {item["node"] for item in picked} != {leaf["path"] for leaf in report_leaves(run, run["leaves"])}:
        raise ValueError("The original acceptance did not settle the complete leaf selection")
    return {"checkpoint": checkpoint, "source": "human_final_accept", "selected": picked}


def _change(before: dict[str, Any] | None, run: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if before is None:
        return "opening", _opening_scope(run)
    if _opening_scope(run) != _opening_scope(before) or run["leaves"] != before["leaves"]:
        raise ValueError("Autopilot owner receipt differs from its original admitted scope")
    checkpoint = before["pending_decision"]
    if run["round"] != before["round"]:
        extra = (
            {"action": "rollback"}
            if run["decision_history"]
            and len(run["decision_history"]) > len(before.get("decision_history") or ())
            and run["decision_history"][-1].get("action") == "rollback"
            else {}
        )
        if checkpoint is None and "revise_routes" in run["admission"]:
            # A blocker-only rejection need not produce an optional feedback note.
            extra.update(_control_flow.revision_fields(run["round_history"][-1]))
            _revision_target(run["admission"], extra)
        return "revision", {
            "checkpoint": checkpoint, "from_round": before["round"], "retained": _completed(run), **extra,
        }
    if run["status"] == "completed" and before["status"] != "completed":
        return "acceptance", _acceptance_original(run, checkpoint)
    reserved = _new_reservations(before, run)
    if reserved:
        return "reservation", {"attempts": reserved}
    return "progress", {}


def _require_history_room(sequence: int, size: int, *, reserve: int = _STOP_STEPS) -> None:
    if sequence > _MAX_HISTORY_STEPS - reserve:
        raise ValueError("Autopilot owner history exceeds its step limit")
    if size > _MAX_HISTORY_BYTES - reserve * _MAX_STEP_BYTES:
        raise ValueError("Autopilot owner history exceeds its byte limit")


def extend(directory: Path, snapshot: dict, epoch: int | None) -> list[dict]:
    """Derive the next receipt from the original reservation before the fenced row update."""
    receipts = []
    before = None
    if epoch is not None:
        before = _records.projection(_records.database(directory), directory.name)
        if before["fencing_epoch"] != epoch:
            raise _records.StaleEpochError()
        receipts = history(before)
        if receipts[-1]["change"] == "acceptance":
            raise ValueError("Autopilot owner writes cannot follow committed final acceptance")
    change, original = _change(before, snapshot)
    if before and (prepared := before.get("prepared_reservation")):
        if change == "reservation":
            if prepared["attempts"] != original["attempts"]:
                raise ValueError("Dispatch differs from the original reserved attempts")
        elif snapshot["status"] not in ("stopping", "stopped") and snapshot.get("prepared_reservation") != prepared:
            raise ValueError("Cannot replace a prepared owner reservation")
    if change == "acceptance":
        _verify_acceptance_selection(receipts, snapshot, original)
    receipt = {"change": change, "round": snapshot["round"], "original": original}
    if len(canonical_json_bytes(receipt)) > _MAX_STEP_BYTES:
        raise ValueError("Autopilot owner step exceeds its byte limit")
    receipts.append(receipt)
    reserve = {"stopping": 1, "stopped": 0}.get(snapshot["status"], _STOP_STEPS)
    _require_history_room(len(receipts), len(canonical_json_bytes(receipts)), reserve=reserve)
    return receipts


def requires_owner_receipts(run_dir: Path) -> bool:
    return has_owner_manifest_marker(run_dir / "manifest")


def require_reserved(run_dir: Path, identity: dict[str, Any], *, manifest_digest: str | None) -> None:
    if manifest_digest is None and not requires_owner_receipts(run_dir):
        return
    snapshot = _records.projection(_records.database(run_dir), run_dir.name)
    receipts = history(snapshot)
    if manifest_digest != snapshot["manifest_digest"] or not requires_owner_receipts(run_dir):
        raise ValueError("Autopilot Agent dispatch differs from its original owner manifest")
    resolve_round_history(run_dir, snapshot)
    require_clock(snapshot.get("owner_clock"))
    attempts = snapshot["in_flight_leaves"]
    reserved = _original_reservations(receipts, {leaf["path"]: leaf for leaf in snapshot["leaves"]})
    if not any(item == reserved.get(item["node"]) and all(item[key] == value for key, value in identity.items())
               for item in attempts):
        raise ValueError("Autopilot Agent dispatch has no matching committed owner reservation")


def _leaf_records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("node"), str)
        or not isinstance(item.get("agent_run_id"), str) or not isinstance(item.get("input_digest"), str)
        or type(item.get("round")) is not int
        for item in value
    ):
        raise ValueError("Invalid Autopilot owner leaf records")
    return value


def _retained_attempts(active: dict[str, dict], selected: Any) -> dict[str, dict]:
    retained: dict[str, dict] = {}
    for receipt in _leaf_records(selected):
        path = receipt["node"]
        attempt = active.get(path)
        if attempt is None or path in retained or receipt.get("grant_sha256") != attempt.get("grant_sha256") or any(
            receipt[key] != attempt[key] for key in ("round", "agent_run_id", "input_digest")
        ):
            raise ValueError("Autopilot owner selection cites a leaf outside its original reservation")
        digest = receipt.get("result_sha256")
        if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None or attempt.get("result_sha256", digest) != digest:
            raise ValueError("Autopilot owner selection differs from its original retained result")
        retained[path] = {**attempt, "result_sha256": digest}
    return retained


def _revision_target(opening, original):
    if "revise_routes" not in opening or original.get("checkpoint") is not None:
        return opening.get("revise_from")
    choice = _control_flow.revision_choice(opening["revise_routes"], original.get("revise_route"))
    if "revise_route" not in original or original.get("revise_target") != choice["revise_target"]:
        raise ValueError("Owner revision differs from admitted revise_routes")
    return choice["revise_target"]


def _revision_attempts(active: dict[str, dict], original: dict, leaves: dict[str, dict], opening: dict) -> dict[str, dict]:
    revise_from = _revision_target(opening, original)
    retained = _retained_attempts(active, original.get("retained"))
    checkpoint = original.get("checkpoint")
    if original.get("action") == "rollback":
        if (
            not isinstance(checkpoint, dict)
            or checkpoint.get("kind") not in ("final_acceptance", "node_checkpoint")
            or checkpoint.get("round") != original["from_round"]
            or retained
        ):
            raise ValueError("Autopilot rollback revision differs from its original checkpoint or retains leaves")
        return retained
    if checkpoint is None or (isinstance(checkpoint, dict) and checkpoint.get("kind") == "final_acceptance"):
        if revise_from is not None:
            expected = leaves.keys() - RoundPlan(list(leaves.values())).affected(revise_from)
            # A human can restart the entire graph after triage skipped the specialists.
            require_complete = checkpoint is None or bool(expected)
            if retained.keys() != expected or (require_complete and active.keys() != leaves.keys()):
                raise ValueError("Selective revision differs from its admitted retained leaf selection")
        elif retained:
            raise ValueError("A full Autopilot revision cannot retain earlier leaf attempts")
        return retained
    if (
        not isinstance(checkpoint, dict) or checkpoint.get("kind") != "node_checkpoint"
        or checkpoint.get("phase") != "after" or not isinstance(checkpoint.get("node"), str)
        or checkpoint["node"] not in active or checkpoint.get("round") != original["from_round"]
    ):
        raise ValueError("Autopilot partial revision lacks its original checkpoint")
    target = checkpoint["node"]
    unaffected = active.keys() - RoundPlan(list(leaves.values())).affected(target)
    if retained.keys() != unaffected:
        raise ValueError("Autopilot partial revision differs from its complete unaffected leaf selection")
    return retained


def _original_reservations(receipts: list[dict[str, Any]], leaves: dict[str, dict]) -> dict[str, dict]:
    active: dict[str, dict] = {}
    agent_ids: set[str] = set()
    for step in receipts:
        original = step["original"]
        if step["change"] == "revision":
            active = _revision_attempts(active, original, leaves, receipts[0]["original"])
        elif step["change"] == "reservation":
            for item in _leaf_records(original.get("attempts")):
                node, agent_id = item["node"], item["agent_run_id"]
                if node not in leaves or node in active or agent_id in agent_ids or item["round"] != step["round"]:
                    raise ValueError("Autopilot reservation differs from its original leaf or round")
                if any(dep not in active for dep in leaves[node]["depends_on"]):
                    raise ValueError("Autopilot reservation lacks an original dependency reservation")
                agent_ids.add(agent_id)
                active[node] = item
    return active


def _verify_acceptance_selection(receipts: list[dict[str, Any]], run: dict[str, Any], original: dict[str, Any]) -> None:
    leaves = {leaf["path"]: leaf for leaf in run["leaves"]}
    active = _original_reservations(receipts, leaves)
    if any(attempt.get("used_custom_runner") is not False for attempt in active.values()):
        raise ValueError("Autopilot owner acceptance requires original native leaf reservations")
    expected = {leaf["path"] for leaf in report_leaves(run, run["leaves"])}
    if active.keys() != expected or _retained_attempts(active, original["selected"]).keys() != expected:
        raise ValueError("Autopilot acceptance differs from the complete original reservation selection")


def confirm_acceptance(run_dir: Path, run: dict[str, Any]) -> str | None:
    if "owner_clock" not in run:
        if requires_owner_receipts(run_dir):
            raise ValueError("Autopilot handoff requires its original owner receipts")
        return None
    snapshot = _records.projection(_records.database(run_dir), run_dir.name)
    resolve_round_history(run_dir, snapshot)
    receipts = history(snapshot)
    if snapshot["fencing_epoch"] != run["fencing_epoch"] or snapshot.get("prepared_reservation"):
        raise ValueError("Autopilot handoff has no matching committed owner acceptance")
    return accepted_selection(run, receipts)


def accepted_selection(run: dict, receipts: list[dict]) -> str:
    """Bind the terminal owner decision to the complete original reservation selection."""
    terminal = receipts[-1]
    if terminal["change"] != "acceptance" or run.get("prepared_reservation"):
        raise ValueError("Autopilot handoff has no matching committed owner acceptance")
    original = terminal["original"]
    if original != _acceptance_original(run, original.get("checkpoint")):
        raise ValueError("Autopilot acceptance differs from its original manual decision or completed leaves")
    _verify_acceptance_selection(receipts, run, original)
    return canonical_sha256(receipts)


def require_ticket(run_dir, ticket):
    require_reserved(
        run_dir, {
            "node": ticket.leaf["path"],
            "round": ticket.round_num,
            "agent_run_id": ticket.agent_run_id,
            "input_digest": ticket.input_digest,
            "window_deadline": ticket.window_deadline,
            **({"grant_sha256": ticket.grant_sha256} if ticket.grant_sha256 else {}),
        },
        manifest_digest=ticket.owner_manifest_digest,
    )
