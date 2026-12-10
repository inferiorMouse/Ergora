"""Bounded coordinator receipts for owner-backed Autopilot runs."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

from ergora.autopilot import _evidence, _projections
from ergora.autopilot._rounds import resolve_round_history, revision_leaves
from ergora.autopilot._types import MAX_RUN_STATE_BYTES, StartOptions
from ergora.autopilot.profiles import FINAL_ACCEPT_GATE
from ergora.definitions.workflows import has_owner_manifest_marker
from ergora.evidence.agent_sources import artifact
from ergora.runtime import budget_clock
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    check_input_path,
    fsync_directory,
    is_link,
    parse_json,
    read_regular_bytes,
    write_atomic_bytes,
)

_SHA256 = re.compile(r"[a-f0-9]{64}")
_PROJECTION_NAME = re.compile(r"projection-[0-9]{8,}-[a-f0-9]{64}\.json")
_TRANSITION_NAME = re.compile(r"(?:step|projection)-([0-9]+)-.*\.json")
_MAX_STEP_BYTES = 131_072
_MAX_HISTORY_STEPS = 4096
_MAX_HISTORY_BYTES = 16 * 1024 * 1024
_STOP_STEPS = 2  # One stopping transition and one stopped transition.
_HEAD = "head.json"
_RESERVATION_FIELDS = frozenset({
    "updated_at",
    "state_sha256",
    "input_seq",
    "cursor",
    "node_states",
    "in_flight",
    "in_flight_leaves",
    "host_check_snapshots",
    "dispatched_host_checks_by_attempt",
    "dispatched_factual_tails_by_attempt",
})


@dataclass(frozen=True)
class PendingReservation:
    control: Path
    previous_head: tuple[int, str]
    sha256: str
    projection_name: str
    snapshot: dict[str, Any]
    attempts: list[dict[str, Any]]
    history_bytes: int


def directory(run_dir: Path) -> Path | None:
    selected = run_dir / "owner-receipts"
    try:
        if is_link(selected):
            raise ValueError("Autopilot owner receipts require an ordinary control directory")
    except FileNotFoundError:
        return None
    if not selected.is_dir():
        raise ValueError("Autopilot owner receipts require an ordinary control directory")
    return check_input_path(selected, run_dir)


def has_committed_head(run_dir: Path) -> bool:
    control = directory(run_dir)
    if control is None or not (control / _HEAD).exists():
        return False
    _read_head(control)
    return True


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


def create(run_dir: Path) -> None:
    (run_dir / "owner-receipts").mkdir(mode=0o700)
    fsync_directory(run_dir)


def _address(sequence: Any, digest: Any) -> tuple[int, str]:
    if type(sequence) is not int or sequence < 1 or not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        raise ValueError("Invalid Autopilot owner receipt address")
    return sequence, digest


def _step_name(sequence: int, digest: str) -> str:
    return f"step-{sequence:08d}-{digest}.json"


def _projection_name(sequence: int, digest: str) -> str:
    return f"projection-{sequence:08d}-{digest}.json"


def _read_bytes(control: Path, name: str, limit: int, *, durable: bool = False) -> bytes:
    path = control / name
    if durable:
        if sys.platform != "linux":
            raise ValueError("Durable owner reservation confirmation requires Linux")
        check_input_path(path, control)
        return artifact(control, name, limit, confirm_durable=True)
    return read_regular_bytes(path, max_bytes=limit, reject_symlink_ancestors=True)


def _read(control: Path, name: str, limit: int, *, durable: bool = False) -> tuple[bytes, dict[str, Any]]:
    try:
        raw = _read_bytes(control, name, limit, durable=durable)
        value = parse_json(raw.decode("utf-8"), "Autopilot owner receipt", finite=True, bounded=True)
    except FileNotFoundError as error:
        raise ValueError(f"Missing Autopilot owner receipt: {name}") from error
    except RecursionError as error:
        raise ValueError(f"Autopilot owner receipt nesting exceeds its limit: {name}") from error
    if not isinstance(value, dict):
        raise ValueError("Invalid Autopilot owner receipt")
    return raw, value


def _read_step(
    control: Path, sequence: int, digest: str, *, durable: bool = False, byte_limit: int = _MAX_STEP_BYTES,
) -> tuple[dict[str, Any], int]:
    raw, step = _read(control, _step_name(sequence, digest), min(_MAX_STEP_BYTES, byte_limit), durable=durable)
    fields = {"schema_version", "sequence", "previous_sha256", "change", "run_id", "round", "projection_sha256", "original"}
    if (
        set(step) != fields or hashlib.sha256(raw).hexdigest() != digest
        or type(step["schema_version"]) is not int or step["schema_version"] != 2
        or type(step["sequence"]) is not int or step["sequence"] != sequence or step["run_id"] != control.parent.name
        or type(step["round"]) is not int or step["round"] < 1 or not isinstance(step["original"], dict)
        or not isinstance(step["change"], str)
    ):
        raise ValueError("Autopilot owner receipt differs from its committed identity")
    _address(sequence, step.get("projection_sha256"))
    return step, len(raw)


def _read_head(control: Path) -> tuple[int, str]:
    _, head = _read(control, _HEAD, 1024)
    return _address(head.get("sequence"), head.get("sha256"))


def _read_projection(control: Path, sequence: int, step: dict[str, Any], *, durable: bool = False) -> dict[str, Any]:
    raw, projection = _read(
        control, _projection_name(sequence, step["projection_sha256"]), MAX_RUN_STATE_BYTES, durable=durable,
    )
    if (
        hashlib.sha256(raw).hexdigest() != step["projection_sha256"] or canonical_json_bytes(projection) + b"\n" != raw
        or projection.get("run_id") != step["run_id"] or projection.get("round") != step["round"]
    ):
        raise ValueError("Autopilot recovery projection differs from its committed owner receipt")
    return projection


def current(control: Path) -> tuple[int, str, dict[str, Any]]:
    # A lockless reader may still have the previous head when the writer retires its projection.
    for _ in range(3):
        sequence, digest = _read_head(control)
        step, _ = _read_step(control, sequence, digest)
        try:
            projection = _read_projection(control, sequence, step)
        except (OSError, ValueError):
            if _read_head(control) == (sequence, digest):
                raise
            continue
        if _read_head(control) == (sequence, digest):
            return sequence, digest, {**step, "snapshot": projection}
    raise ValueError("Autopilot owner head changed while reading its recovery projection")


def history(control: Path) -> tuple[str, list[dict[str, Any]]]:
    sequence, head, step = current(control)
    resolve_round_history(control.parent, step["snapshot"])
    _, receipts, _ = _read_history(control, (sequence, head))
    return head, receipts


def _read_history(control: Path, start: tuple[int, str] | None = None) -> tuple[str, list[dict[str, Any]], int]:
    sequence, head = _read_head(control) if start is None else start
    if sequence > _MAX_HISTORY_STEPS:
        raise ValueError("Autopilot owner history exceeds its step limit")
    step, size = _read_step(control, sequence, head, byte_limit=_MAX_HISTORY_BYTES)
    remaining_bytes = _MAX_HISTORY_BYTES - size
    receipts = [step]
    while sequence > 1:
        sequence, digest = _address(sequence - 1, step.get("previous_sha256"))
        if remaining_bytes <= 0:
            raise ValueError("Autopilot owner history exceeds its byte limit")
        step, size = _read_step(control, sequence, digest, byte_limit=remaining_bytes)
        remaining_bytes -= size
        receipts.append(step)
    if step.get("previous_sha256") is not None or step.get("change") != "opening":
        raise ValueError("Autopilot owner receipt history has no original opening")
    receipts.reverse()
    _verify_rounds(receipts)
    return head, receipts, _MAX_HISTORY_BYTES - remaining_bytes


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
    if "render_policy" in run:
        scope["render_policy"] = run["render_policy"]
    if "projection_policy" in run:
        scope["projection_policy"] = run["projection_policy"]
    if "revise_from" in run.get("admission", {}):
        scope["revise_from"] = run["admission"]["revise_from"]
    if "preset_leaf_projections" in run.get("admission", {}):
        scope["preset_leaf_projections"] = run["admission"]["preset_leaf_projections"]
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
    if {item["node"] for item in picked} != {leaf["path"] for leaf in run["leaves"]}:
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
        return "revision", {
            "checkpoint": checkpoint, "from_round": before["round"], "retained": _completed(run), **extra,
        }
    if run["status"] == "completed" and before["status"] != "completed":
        return "acceptance", _acceptance_original(run, checkpoint)
    reserved = _new_reservations(before, run)
    if reserved:
        return "reservation", {"attempts": reserved}
    return "progress", {}


def _publish_original(control: Path, name: str, data: bytes, limit: int) -> None:
    try:
        write_atomic_bytes(control / name, data, exclusive=True)
    except FileExistsError:
        if _read_bytes(control, name, limit, durable=True) != data:
            raise ValueError("Uncommitted Autopilot owner file differs from its original bytes") from None


def _publish_head(control: Path, sequence: int, digest: str) -> None:
    write_atomic_bytes(control / _HEAD, canonical_json_bytes({"sequence": sequence, "sha256": digest}) + b"\n")


def _pending_transition(
    control: Path, sequence: int, head: str,
) -> tuple[str, dict[str, Any]] | None:
    # The state lock protects this sequence. Only a head publication authorizes a send.
    steps = list(islice(control.glob(f"step-{sequence:08d}-*.json"), 2))
    projections = list(islice(control.glob(f"projection-{sequence:08d}-*.json"), 2))
    if not steps and not projections:
        return None
    if not steps and len(projections) == 1:
        if _PROJECTION_NAME.fullmatch(projections[0].name) is None:
            raise ValueError("Invalid staged Autopilot owner projection")
        _unlink_staged_projection(projections[0])
        fsync_directory(control)
        return None
    if len(steps) != 1 or len(projections) != 1:
        raise ValueError("Uncommitted Autopilot work does not have one step and projection")
    _, step_sha = _address(sequence, steps[0].stem.rsplit("-", 1)[-1])
    step, _ = _read_step(control, sequence, step_sha)
    if step["previous_sha256"] != head or projections[0].name != _projection_name(sequence, step["projection_sha256"]):
        raise ValueError("Uncommitted Autopilot work does not follow its original head or projection")
    if step.get("change") == "reservation":
        return step_sha, step
    if step.get("change") not in ("progress", "revision", "acceptance"):
        raise ValueError("Invalid uncommitted Autopilot owner transition")
    _read_projection(control, sequence, step)
    _discard_transition(control, steps[0], projections[0])
    return None


def _unlink_staged_projection(path: Path) -> None:
    try:
        path.unlink()
    except IsADirectoryError as error:
        raise ValueError(f"Staged Autopilot owner projection is a directory: {path.name}") from error


def _discard_transition(control: Path, step: Path, projection: Path) -> None:
    # A restart can clear an orphan projection after the step's removal is durable.
    step.unlink()
    fsync_directory(control)
    _unlink_staged_projection(projection)
    fsync_directory(control)


def _retire_projections(control: Path, keep: str | None) -> None:
    retired = False
    with suppress(OSError):
        for path in control.iterdir():
            # Interrupted atomic publication can also leave its staging link behind.
            if path.name != keep and (_PROJECTION_NAME.fullmatch(path.name) or path.name.startswith(".pending-")):
                with suppress(OSError):
                    path.unlink()
                    retired = True
    if retired:
        # Retirement can be retried. A published head cannot depend on dropping old projections.
        with suppress(OSError):
            fsync_directory(control)


def _require_history_room(sequence: int, size: int, *, reserve: int = _STOP_STEPS) -> None:
    if sequence > _MAX_HISTORY_STEPS - reserve:
        raise ValueError("Autopilot owner history exceeds its step limit")
    if size > _MAX_HISTORY_BYTES - reserve * _MAX_STEP_BYTES:
        raise ValueError("Autopilot owner history exceeds its byte limit")


def commit(control: Path, snapshot: dict[str, Any], *, opening: bool = False) -> None:
    """Publish under the coordinator's state lock before projecting or permitting a send."""
    receipts: list[dict[str, Any]] = []
    used_bytes = 0
    if opening:
        previous, digest, before, committed_projection = 0, None, None, None
        if (control / _HEAD).exists():
            raise ValueError("The Autopilot owner opening already exists")
    else:
        previous, digest, step = current(control)
        if step["change"] == "acceptance":
            raise ValueError("Autopilot owner writes cannot follow committed final acceptance")
        before = step["snapshot"]
        committed_projection = _projection_name(previous, step["projection_sha256"])
        _, receipts, used_bytes = _read_history(control)
    sequence = previous + 1
    change, original = _change(before, snapshot)
    if change == "acceptance":
        _verify_acceptance_selection(receipts, snapshot, original)
    stop_steps = {"stopping": 1, "stopped": 0}.get(snapshot["status"], _STOP_STEPS)
    if stop_steps == _STOP_STEPS and digest is not None and _pending_transition(control, sequence, digest) is not None:
        raise ValueError("An Autopilot owner reservation is uncommitted at the current head")
    projection = canonical_json_bytes(snapshot) + b"\n"
    if len(projection) > MAX_RUN_STATE_BYTES:
        raise ValueError("Autopilot recovery projection exceeds its byte limit")
    projection_sha = hashlib.sha256(projection).hexdigest()
    projection_name = _projection_name(sequence, projection_sha)
    record = {
        "schema_version": 2, "sequence": sequence, "previous_sha256": digest, "change": change,
        "run_id": snapshot["run_id"], "round": snapshot["round"], "projection_sha256": projection_sha,
        "original": original,
    }
    raw = canonical_json_bytes(record) + b"\n"
    if len(raw) > _MAX_STEP_BYTES:
        raise ValueError("Autopilot owner step exceeds its byte limit")
    _require_history_room(sequence, used_bytes + len(raw), reserve=stop_steps)
    step_sha = hashlib.sha256(raw).hexdigest()
    _retire_projections(control, committed_projection)
    _publish_original(control, projection_name, projection, MAX_RUN_STATE_BYTES)
    _publish_original(control, _step_name(sequence, step_sha), raw, _MAX_STEP_BYTES)
    _publish_head(control, sequence, step_sha)
    _retire_projections(control, projection_name)


def _never_committed(control: Path, head: str, attempts: list[dict[str, Any]]) -> int | None:
    original_head, receipts, used_bytes = _read_history(control)
    ids = {item["agent_run_id"] for item in attempts}
    if original_head != head or len(ids) != len(attempts) or any(
        item["agent_run_id"] in ids
        for step in receipts if step["change"] == "reservation"
        for item in _leaf_records(step["original"].get("attempts"))
    ):
        return None
    return used_bytes


def _require_reservation_only(directory: Path, before: dict[str, Any], pending: dict[str, Any]) -> None:
    original = {key: value for key, value in before.items() if key not in _RESERVATION_FIELDS}
    retry = {key: value for key, value in pending.items() if key not in _RESERVATION_FIELDS}
    body = {key: value for key, value in pending.items() if key != "state_sha256"}
    if (canonical_sha256(resolve_round_history(directory, original)) != canonical_sha256(resolve_round_history(directory, retry))
            or pending.get("state_sha256") != canonical_sha256(body)):
        raise ValueError("Uncommitted Autopilot reservation differs from the original policy or state identity")


def _require_dispatched_nodes(snapshot: dict[str, Any], attempts: list[dict[str, Any]]) -> None:
    for attempt in attempts:
        node = snapshot["node_states"].get(attempt["node"])
        if not isinstance(node, dict):
            raise ValueError("Uncommitted Autopilot attempt refers to an unknown or invalid node")
        if (
            node.get("status") != "dispatched" or node.get("last_run_id") != attempt["agent_run_id"]
            or node.get("last_input_digest") != attempt["input_digest"]
            or node.get("last_task_sha256") != attempt.get("task_sha256")
            or attempt.get("used_custom_runner") is not False
        ):
            raise ValueError("Uncommitted Autopilot leaf differs from its original reserved attempt")


_FACTUAL_RESERVATION_MAP_FIELDS = (
    "host_check_snapshots",
    "dispatched_host_checks_by_attempt",
    "dispatched_factual_tails_by_attempt",
)


def _require_optional_map_field(snapshot: dict[str, Any], key: str) -> dict[str, Any] | None:
    if key not in snapshot:
        return None
    val = snapshot[key]
    if not isinstance(val, dict):
        raise ValueError(f"Uncommitted Autopilot reservation has malformed {key} field")
    return val


def _require_map_field_matches(pending: dict[str, Any], key: str, expected: dict[str, Any] | None) -> None:
    actual = _require_optional_map_field(pending, key)
    if expected is None:
        if actual is not None:
            raise ValueError(f"Uncommitted Autopilot reservation unexpectedly added {key}")
        return
    if actual is None or canonical_json_bytes(actual) != canonical_json_bytes(expected):
        raise ValueError(f"Uncommitted Autopilot reservation {key} differs from the original round state")


def _require_dispatched_host_checks(
    before: dict[str, Any], pending: dict[str, Any], attempts: list[dict[str, Any]],
) -> None:
    if not _projections.has_projection_policy(before):
        for key in _FACTUAL_RESERVATION_MAP_FIELDS:
            if (key in pending) != (key in before) or (
                key in before and canonical_json_bytes(pending[key]) != canonical_json_bytes(before[key])
            ):
                raise ValueError(f"Uncommitted Autopilot reservation modified {key} without projection policy")
        return
    before_maps = {key: _require_optional_map_field(before, key) for key in _FACTUAL_RESERVATION_MAP_FIELDS}
    target_round = before.get("round")
    raw_live = before.get("host_check_receipts")
    expected_live = [
        dict(item)
        for item in (raw_live or ())
        if isinstance(item, dict) and type(item.get("round")) is int and item.get("round") == target_round
    ] if isinstance(raw_live, list) else []
    leaves = {
        item["path"]: item
        for item in before.get("leaves") or ()
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    factual_attempts = [
        (attempt, leaves[attempt["node"]])
        for attempt in attempts
        if attempt["node"] in leaves
        and _projections.effective_run_projection(before, leaves[attempt["node"]]).mode
        == _projections.PROJECTION_REVIEWER_FACTUAL
    ]
    if not factual_attempts:
        for key, expected in before_maps.items():
            _require_map_field_matches(pending, key, expected)
        return
    expected_snaps = dict(before_maps["host_check_snapshots"] or {})
    expected_checks = dict(before_maps["dispatched_host_checks_by_attempt"] or {})
    before_tails = dict(before_maps["dispatched_factual_tails_by_attempt"] or {})
    check_digest = canonical_sha256(expected_live)
    expected_snaps[check_digest] = expected_live
    new_tail_digests: dict[str, set[str]] = {}
    for attempt, leaf in factual_attempts:
        attempt_id = attempt["agent_run_id"]
        expected_checks[attempt_id] = check_digest
        new_tail_digests[attempt_id] = _projections.allowed_factual_tail_digests(before, leaf)
    _require_map_field_matches(pending, "host_check_snapshots", expected_snaps)
    _require_map_field_matches(pending, "dispatched_host_checks_by_attempt", expected_checks)
    pending_tails = pending.get("dispatched_factual_tails_by_attempt")
    expected_tail_keys = set(before_tails) | set(new_tail_digests)
    if (
        not isinstance(pending_tails, dict)
        or set(pending_tails) != expected_tail_keys
        or any(
            canonical_json_bytes(pending_tails[k]) != canonical_json_bytes(v)
            for k, v in before_tails.items()
            if k not in new_tail_digests
        )
        or any(
            not isinstance(pending_tails.get(aid), str) or pending_tails[aid] not in allowed
            for aid, allowed in new_tail_digests.items()
        )
    ):
        raise ValueError("Uncommitted Autopilot reservation dispatched_factual_tails_by_attempt differs from host state")


def pending_reservation(run_dir: Path, run: dict[str, Any]) -> PendingReservation | None:
    """Read the exact next reservation under the coordinator's state lock."""
    control = directory(run_dir)
    if control is None:
        return None
    sequence, head, committed = current(control)
    next_sequence = sequence + 1
    transition = _pending_transition(control, next_sequence, head)
    if transition is None:
        return None
    step_sha, recorded = transition
    before = committed["snapshot"]
    if before["status"] != "running":
        raise ValueError("Uncommitted Autopilot work cannot be recovered as one original reservation batch")
    step, _ = _read_step(control, next_sequence, step_sha, durable=True)
    if step != recorded:
        raise ValueError("Uncommitted Autopilot reservation changed during recovery")
    projection_name = _projection_name(next_sequence, step["projection_sha256"])
    if run["state_sha256"] != before["state_sha256"]:
        raise ValueError("Autopilot state changed before the original reservation could be recovered")
    snapshot = _read_projection(control, next_sequence, step, durable=True)
    _require_reservation_only(run_dir, before, snapshot)
    attempts = _leaf_records(step["original"].get("attempts"))
    history_bytes = (
        _never_committed(control, head, attempts)
        if attempts and attempts == _new_reservations(before, snapshot)
        else None
    )
    if history_bytes is None:
        raise ValueError("Cannot prove that the uncommitted Autopilot reservations were never committed for sending")
    _require_dispatched_nodes(snapshot, attempts)
    _require_dispatched_host_checks(before, snapshot, attempts)
    return PendingReservation(control, (sequence, head), step_sha, projection_name, snapshot, attempts, history_bytes)


def recommit_reservation(pending: PendingReservation) -> None:
    """Commit the verified original step while the same coordinator lock is still held."""
    sequence = _reservation_sequence(pending)
    name = _step_name(sequence, pending.sha256)
    _require_history_room(sequence, pending.history_bytes + len(_read_bytes(pending.control, name, _MAX_STEP_BYTES)))
    resolve_round_history(pending.control.parent, pending.snapshot)
    _publish_head(pending.control, sequence, pending.sha256)
    _retire_projections(pending.control, pending.projection_name)


def _reservation_sequence(pending: PendingReservation) -> int:
    if _read_head(pending.control) != pending.previous_head:
        raise ValueError("Autopilot owner head changed before original reservation recovery")
    return pending.previous_head[0] + 1


def discard_backfill(pending: PendingReservation) -> None:
    """Discard a verified unsent backfill under the coordinator's state lock."""
    sequence = _reservation_sequence(pending)
    _discard_transition(
        pending.control, pending.control / _step_name(sequence, pending.sha256), pending.control / pending.projection_name,
    )


def requires_owner_receipts(run_dir: Path) -> bool:
    return has_owner_manifest_marker(run_dir / "manifest")


def require_reserved(run_dir: Path, identity: dict[str, Any], *, manifest_digest: str | None) -> None:
    control = directory(run_dir)
    if control is None:
        if manifest_digest is not None or requires_owner_receipts(run_dir):
            raise ValueError("Autopilot Agent dispatch requires its original owner receipts")
        return
    _, _, step = current(control)
    if (
        manifest_digest is None or step["snapshot"]["manifest_digest"] != manifest_digest
        or not requires_owner_receipts(run_dir)
    ):
        raise ValueError("Autopilot Agent dispatch differs from its original owner manifest")
    resolve_round_history(run_dir, step["snapshot"])
    require_clock(step["snapshot"].get("owner_clock"))
    attempts = step["snapshot"]["in_flight_leaves"]
    if not any(all(item[key] == value for key, value in identity.items()) for item in attempts):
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


def _revision_attempts(active: dict[str, dict], original: dict, leaves: dict[str, dict], revise_from: str | None) -> dict[str, dict]:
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
    if checkpoint is None and revise_from is not None:
        if active.keys() != leaves.keys() or retained.keys() != leaves.keys() - revision_leaves(leaves, revise_from):
            raise ValueError("Selective revision differs from its admitted retained leaf selection")
        return retained
    if checkpoint is None or (isinstance(checkpoint, dict) and checkpoint.get("kind") == "final_acceptance"):
        if retained:
            raise ValueError("A full Autopilot revision cannot retain earlier leaf attempts")
        return retained
    if (
        not isinstance(checkpoint, dict) or checkpoint.get("kind") != "node_checkpoint"
        or checkpoint.get("phase") != "after" or not isinstance(checkpoint.get("node"), str)
        or checkpoint["node"] not in active or checkpoint.get("round") != original["from_round"]
    ):
        raise ValueError("Autopilot partial revision lacks its original checkpoint")
    target = checkpoint["node"]
    unaffected = {path for path in active if path != target and target not in leaves[path]["depends_on"]}
    if retained.keys() != unaffected:
        raise ValueError("Autopilot partial revision differs from its complete unaffected leaf selection")
    return retained


def _original_reservations(receipts: list[dict[str, Any]], leaves: dict[str, dict]) -> dict[str, dict]:
    active: dict[str, dict] = {}
    agent_ids: set[str] = set()
    for step in receipts:
        original = step["original"]
        if step["change"] == "revision":
            active = _revision_attempts(active, original, leaves, receipts[0]["original"].get("revise_from"))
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
    if _retained_attempts(active, original["selected"]).keys() != leaves.keys():
        raise ValueError("Autopilot acceptance differs from the complete original reservation selection")


def _require_terminal_head(control: Path, sequence: int) -> None:
    for path in control.iterdir():
        match = _TRANSITION_NAME.fullmatch(path.name)
        if match is not None and int(match[1]) > sequence:
            raise ValueError("Uncommitted Autopilot owner work follows final acceptance")


def confirm_acceptance(run_dir: Path, run: dict[str, Any]) -> str | None:
    control = directory(run_dir)
    if control is None:
        if "owner_clock" in run or requires_owner_receipts(run_dir):
            raise ValueError("Autopilot handoff requires its original owner receipts")
        return None
    head, receipts = history(control)
    terminal = receipts[-1]
    projection = _read_projection(control, terminal["sequence"], terminal)
    verified = resolve_round_history(run_dir, projection)
    if (
        terminal["change"] != "acceptance" or canonical_sha256(verified) != canonical_sha256(_evidence.compact(run))
        or receipts[0]["original"] != _opening_scope(run)
    ):
        raise ValueError("Autopilot handoff has no matching committed owner acceptance")
    _require_terminal_head(control, terminal["sequence"])
    original = terminal["original"]
    if original != _acceptance_original(run, original.get("checkpoint")):
        raise ValueError("Autopilot acceptance differs from its original manual decision or completed leaves")
    _verify_acceptance_selection(receipts, run, original)
    return head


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
