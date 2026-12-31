"""Read the small shot index against original operation, contract and immutable terminal bytes."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from ergora.autopilot.policy import confirmation, paired, trial_custody
from ergora.autopilot.state import external_ops
from ergora.autopilot.workspace.receipts import evidence
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.storage import blobs
from ergora.storage.assets import decode_record
from ergora.storage.state import State


def shots(run: dict) -> Iterator[dict]:
    for row in (*run.get("round_history", ()), run):
        yield from row.get("trial_measurements", ())


def expected_measurement_comparator(
    run: dict,
    *,
    role: str,
    candidate_commit: str,
    round_start_head: str | None,
    allow_baseline: bool = False,
) -> str | None:
    """Return the host-bound comparator: opening incumbent, or frozen baseline for unchanged final confirmation."""
    if (role == "final" or allow_baseline) and round_start_head and candidate_commit == round_start_head:
        baseline = (run.get("initial_context") or {}).get("workspace_baseline_head")
        if isinstance(baseline, str) and baseline and baseline != candidate_commit:
            return baseline
    return round_start_head


def prior_comparable_selection(
    run: dict,
    *,
    candidate_commit: str,
    comparator_commit: str,
    contract_sha256: str,
    before_sequence: tuple[int, int],
    history: list[dict] | None = None,
) -> dict | None:
    """Return the latest durable comparable winning selection strictly before ``before_sequence``."""
    grant = run.get("revised_contract") or (run.get("admission") or {}).get("measurement_contract") or {}
    role_map = grant.get("measurement_roles")
    rows = history if history is not None else list(shots(run))
    selected: dict | None = None
    for row in rows:
        seq = (row.get("round"), row.get("ordinal"))
        if type(seq[0]) is not int or type(seq[1]) is not int or not (seq < before_sequence):
            continue
        role = row.get("measurement_role") or confirmation.resolve_measurement_role(row["configuration_ref"], role_map)
        if (
            role == "comparable"
            and row.get("verified_gain") is True
            and row.get("status") == "measured"
            and row.get("candidate_commit") == candidate_commit
            and row.get("comparator_commit") == comparator_commit
            and row.get("contract_sha256") == contract_sha256
        ):
            selected = row
    return selected


def retain_attempt(state: State, run: dict, path: str) -> None:
    """Keep a completed invocation when the logical writer or reviewer is reopened."""
    node = run["node_states"][path]
    if node["status"] != "completed" or node["completed_round"] != run["round"]:
        raise ValueError("Only a completed sprint attempt can be retained")
    writer = run["admission"]["trial_roles"]["writer"]
    attempt = node["last_run_id"]
    snapshot = {"run_id": run["run_id"], "round": run["round"], "node": path, "state": node,
                "writer": run["node_states"][writer]["last_run_id"]}
    digest = blobs.put_blob(state, canonical_json_bytes(snapshot), "application/json")
    run.setdefault("sprint_attempts", {})[attempt] = {"node": path, "snapshot": digest}


def retain_terminated_attempt(state: State, run: dict, path: str) -> None:
    """Keep a terminated writer invocation so cold verification preserves its provenance across retries/archival."""
    node = run["node_states"][path]
    writer = run["admission"]["trial_roles"]["writer"]
    attempt = node.get("last_run_id")
    if path != writer or node.get("status") not in ("failed", "cancelled") or not isinstance(attempt, str) or not attempt:
        raise ValueError("Only a terminated sprint writer attempt can be retained")
    snapshot = {"run_id": run["run_id"], "round": run["round"], "node": path, "state": dict(node), "writer": attempt}
    digest = blobs.put_blob(state, canonical_json_bytes(snapshot), "application/json")
    run.setdefault("terminated_attempts", {})[attempt] = {"node": path, "snapshot": digest}


def retained_views(state: State, run: dict, entry: dict) -> Iterator[tuple[dict, str, dict]]:
    """Reconstruct the exact workspace seen by earlier reviewers, including a later remeasurement."""
    if not entry.get("sprint_attempts"):
        return
    roles = run["admission"]["trial_roles"]
    writer = roles["writer"]
    snapshots = {}
    for attempt, ref in entry["sprint_attempts"].items():
        item = decode_record(blobs.get_blob(state, ref["snapshot"]))
        node = item["state"]
        if (item["node"] != ref["node"] or item["node"] not in (writer, roles["reviewer"])
                or item["round"] != entry["round"] or item["run_id"] != run["run_id"]
                or node["status"] != "completed" or node["completed_round"] != entry["round"]
                or node["last_run_id"] != attempt or entry["node_states"][item["node"]]["last_run_id"] == attempt):
            raise ValueError("Retained sprint attempt differs from its original invocation")
        snapshots[attempt] = item
    for item in snapshots.values():
        path, node = item["node"], item["state"]
        nodes = {**entry["node_states"], path: node}
        if item["writer"] != nodes[writer]["last_run_id"]:
            original = snapshots.get(item["writer"])
            if path == writer or not original or original["node"] != writer:
                raise ValueError("Missing original sprint writer for retained review")
            nodes[writer] = original["state"]
        yield {**run, **entry, "node_states": nodes}, path, node


def authenticate(state: State, contract: dict, digest: str, *, db=None) -> tuple[dict, dict]:
    observed = decode_record(blobs.get_blob(state, digest, db=db))
    bound = {**contract, "authenticated_receipts": {contract["op_id"]: digest}}
    if (trial_custody.canonical_receipt_digest(observed) != digest
            or not trial_custody.authenticated_measurement(observed, admitted_contract=bound)):
        raise ValueError("Measurement differs from the original reservation")
    return observed, bound


def index_entry(contract: dict, pending: dict, observed: dict, bound: dict, artifact_sha256: str, manifest_sha256: str,
                *, host_summary_ref: str | None = None) -> dict:
    comparison = trial_custody.comparable_gain(observed, bound)
    row = {
        **pending, "artifact_sha256": artifact_sha256, "manifest_sha256": manifest_sha256, "measurement_ref": canonical_sha256(observed),
        "status": observed["status"], "verified_gain": comparison,
        **{key: contract[key] for key in ("candidate_commit", "candidate_ref", "comparator_commit", "contract_sha256",
                                          "configuration_ref", "package_sha256", "purpose", "round", "ordinal")},
        **({"measurement_role": contract["measurement_role"]} if "measurement_role" in contract else {}),
        **({"selection_op_id": contract["selection_op_id"]} if "selection_op_id" in contract else {}),
        **({"selection_sequence": list(contract["selection_sequence"])} if "selection_sequence" in contract else {}),
    }
    if controls := trial_custody.contradictory_controls(observed, bound):
        row["control_refs"] = {ref: control["subject"] for ref, control in controls.items()}
    if comparison is not None:
        row["score"] = paired._paired_score({**observed, "window_sha256": observed["scoring_window_digest"]})
        row["comparator_score"] = paired.comparator_score(observed)
        row["delta_score"] = row["score"] - row["comparator_score"]
        if ci_summary := trial_custody.paired_ci_summary(observed, bound):
            row["ci_summary"] = ci_summary
    elif observed.get("paired_samples") and observed["status"] in ("numerical_rejected", "oom", "measured"):
        row["raw_score"] = paired._paired_score({**observed, "window_sha256": observed["scoring_window_digest"]})
        row["raw_comparator_score"] = paired.comparator_score(observed)
    if "failed_comparison" in observed:
        row["failed_comparison"] = dict(observed["failed_comparison"])
    if "profile_summary" in observed:
        row["profile_summary"] = observed["profile_summary"]
    if host_summary_ref is not None:
        row["host_summary_ref"] = host_summary_ref
    if "peak_hbm_gib" in observed:
        row["peak_hbm_gib"] = observed["peak_hbm_gib"]
    if observed.get("warning_signatures"):
        row["warning_signatures_sha256"] = canonical_sha256(observed["warning_signatures"])
    return row


def verify(state: State, run: dict, journal: dict, *, directory: Path) -> None:
    """A mutable projection cannot substitute a different shot or refund a prior debit."""
    grant = run.get("admission", {}).get("measurement_contract")
    if not grant:
        if any(key in row for row in (*run.get("round_history", ()), run)
               for key in ("shots_spent", "pending_measurement", "trial_measurements", "terminated_measurements",
                           "terminated_attempts", "contract_revisions", "sprint_attempts")):
            raise ValueError("Measurement history without a frozen grant")
        return
    state.read_query(lambda db: _verify_journal(db, state, run, grant, dict(journal), directory))
    _verify_revisions(state, run, grant)


def _verify_journal(db, state: State, run: dict, grant: dict, journal: dict, directory: Path) -> None:
    if run.get("shots_spent", 0) != len(journal) or len(journal) > grant["shot_limit"]:
        raise ValueError("Measurement debit differs from the campaign allowance or original journal")
    versions = {canonical_sha256(grant): grant}
    verified_configs = set()
    for revision in run.get("contract_revisions", ()):
        ref = revision["replacement_sha256"]
        versions[ref] = decode_record(blobs.get_blob(state, ref, db=db))
    settled_prefix: list[dict] = []
    for entry in (*run.get("round_history", ()), run):
        writer = run["admission"]["trial_roles"]["writer"]
        retained = entry.get("sprint_attempts", {})
        terminated_retained = entry.get("terminated_attempts", {})
        if not isinstance(terminated_retained, dict):
            raise ValueError("Invalid terminated_attempts map")
        trial_rows: list[dict] = list(entry.get("trial_measurements", ()))
        terminated_rows: list[dict] = list(entry.get("terminated_measurements", ()))
        writer_id = entry["node_states"][writer]["last_run_id"]
        if any(shot["attempt_id"] != writer_id and retained.get(shot["attempt_id"], {}).get("node") != writer
               for shot in trial_rows):
            raise ValueError("Missing retained measurement writer")
        terminated_ids = {shot["attempt_id"] for shot in terminated_rows}
        if not set(terminated_retained).issubset(terminated_ids):
            raise ValueError("Retained terminated writer does not match any terminated measurement")
        writer_node = entry["node_states"][writer]
        for shot in terminated_rows:
            attempt_id = shot["attempt_id"]
            ref = terminated_retained.get(attempt_id)
            if not isinstance(ref, dict) or ref.get("node") != writer or not isinstance(ref.get("snapshot"), str):
                raise ValueError("Missing retained terminated measurement writer")
            item = decode_record(blobs.get_blob(state, ref["snapshot"], db=db))
            snap_node = item.get("state")
            if (
                item.get("run_id") != run["run_id"]
                or item.get("round") != entry["round"]
                or item.get("node") != writer
                or item.get("writer") != attempt_id
                or not isinstance(snap_node, dict)
                or snap_node.get("last_run_id") != attempt_id
                or snap_node.get("status") not in ("failed", "cancelled")
            ):
                raise ValueError("Retained terminated writer differs from its original invocation")
            if attempt_id == writer_id and writer_node.get("status") != snap_node.get("status"):
                raise ValueError("Terminated writer state differs from its retained snapshot")
        tagged: list[tuple[dict, str]] = [
            *((shot, "trial") for shot in trial_rows),
            *((shot, "terminated") for shot in terminated_rows),
        ]
        if any(type(row.get("ordinal")) is not int or row["ordinal"] < 1 for row, _ in tagged):
            raise ValueError("Measurement history lacks valid ordinals")
        tagged.sort(key=lambda item: item[0]["ordinal"])
        if [row["ordinal"] for row, _ in tagged] != list(range(1, len(tagged) + 1)):
            raise ValueError("Measurement history ordinals are non-sequential")
        cancelled = entry.get("cancelled_measurement")
        pending = entry.get("pending_measurement") or cancelled
        if pending is not None:
            tagged.append((pending, "pending"))
        for ordinal, (row, kind) in enumerate(tagged, 1):
            contract = decode_record(blobs.get_blob(state, row["contract_ref"], db=db))
            op = journal.pop(row["op_id"], None)
            if (not op or op["attempt_id"] != row["attempt_id"] or op["provider"] != grant["provider"]
                    or row["provider"] != op["provider"] or op["request_digest"] != row["request_sha256"]
                    or op["leaf_path"] != run["admission"]["trial_roles"]["writer"]
                    or contract["contract_sha256"] not in versions):
                raise ValueError("Measurement history differs from its journal")
            version = versions[contract["contract_sha256"]]
            request = {k: contract[k] for k in ("candidate_commit", "configuration_ref", "purpose")}
            configuration = version["configurations"].get(request["configuration_ref"])
            intent = trial_custody.validate_measure_request(
                request, run_id=run["run_id"], round=entry["round"], ordinal=ordinal, configuration_sha256=configuration,
            )
            sel_op_id: str | None = None
            sel_seq: tuple[int, int] | None = None
            if "measurement_roles" in version or "require_cold_final" in version:
                role = confirmation.resolve_measurement_role(
                    request["configuration_ref"], version.get("measurement_roles"),
                )
                if role == "final":
                    sel_op_id = contract.get("selection_op_id")
                    raw_seq = contract.get("selection_sequence")
                    if (
                        not isinstance(sel_op_id, str)
                        or not isinstance(raw_seq, list)
                        or len(raw_seq) != 2
                        or not all(type(v) is int and v >= 1 for v in raw_seq)
                    ):
                        raise ValueError("Cold final measurement lacks its prior durable selection binding")
                    sel_seq = (raw_seq[0], raw_seq[1])
                    matched = next(
                        (
                            prior for prior in settled_prefix
                            if prior["op_id"] == sel_op_id
                            and (prior["round"], prior["ordinal"]) == sel_seq
                            and (prior["round"], prior["ordinal"]) < (entry["round"], ordinal)
                            and prior.get("verified_gain") is True
                            and prior.get("status") == "measured"
                            and prior.get("candidate_commit") == contract["candidate_commit"]
                            and prior.get("comparator_commit") == contract["comparator_commit"]
                            and prior.get("contract_sha256") == contract["contract_sha256"]
                            and (
                                prior.get("measurement_role")
                                or confirmation.resolve_measurement_role(
                                    prior["configuration_ref"], version.get("measurement_roles"),
                                )
                            ) == "comparable"
                        ),
                        None,
                    )
                    if matched is None:
                        raise ValueError("Cold final measurement differs from its prior durable comparable selection")
            expected_contract = trial_custody.reserved_contract(
                version, intent, contract["comparator_commit"],
                selection_op_id=sel_op_id, selection_sequence=sel_seq,
            )
            if (contract != expected_contract
                    or op["op_id"] != intent["operation_key"] or op["request_digest"] != intent["request_sha256"]):
                raise ValueError("Measurement differs from the frozen request")
            if configuration not in verified_configs:
                blobs.get_blob(state, configuration, db=db)
                verified_configs.add(configuration)
            if kind == "pending":
                if cancelled is not None:
                    if cancelled != row or run["status"] != "stopped" or "pending_measurement" in run:
                        raise ValueError("Invalid cancelled measurement")
                    external_ops.require_measurement_stop_tx(db, row)
                elif op["state"] == "cancelled" and not run.get("stop_request"):
                    raise ValueError("Measurement cancellation without STOP")
                if (entry is not run or op["state"] == "succeeded" or version != run.get("revised_contract", grant)
                        or run["node_states"][op["leaf_path"]]["last_run_id"] != op["attempt_id"]):
                    raise ValueError("Pending measurement differs from the original active writer")
                continue
            if kind == "terminated":
                capture_status = row.get("capture_status")
                if (capture_status not in ("timed_out", "failed", "cancelled")
                        or op["state"] != capture_status
                        or not op["external_handle"]
                        or op["provider"] == "pinned_local_verifier"
                        or op["result_document"] != {"kind": "measurement_terminated", **row}):
                    raise ValueError("Missing original terminated measurement")
                observed, _ = authenticate(state, contract, row["measurement_ref"], db=db)
                if observed.get("producer_kind") != "host_collector_verified" or observed.get("cleanup_confirmed") is not True:
                    raise ValueError("Terminated measurement lacks confirmed remote cleanup")
                summary_ref = row.get("host_summary_ref")
                if summary_ref is not None:
                    external_ops.read_host_summary(state, summary_ref, db=db)
                reservation = {k: row[k] for k in ("op_id", "attempt_id", "contract_ref", "request_sha256", "provider")}
                expected_terminated = {
                    **reservation,
                    "measurement_ref": canonical_sha256(observed),
                    "status": observed["status"],
                    "cleanup_confirmed": True,
                    "capture_status": capture_status,
                    "round": contract["round"],
                    "ordinal": contract["ordinal"],
                    "candidate_commit": contract["candidate_commit"],
                    "comparator_commit": contract["comparator_commit"],
                    "configuration_ref": contract["configuration_ref"],
                    "contract_sha256": contract["contract_sha256"],
                    "purpose": contract["purpose"],
                    **({"host_summary_ref": summary_ref} if summary_ref is not None else {}),
                }
                if canonical_json_bytes(expected_terminated) != canonical_json_bytes(row):
                    raise ValueError("Terminated measurement differs from the authenticated result")
                continue
            if op["state"] != "succeeded" or not op["external_handle"] or op["result_document"] != {"kind": "measurement", **row}:
                raise ValueError("Missing original terminal measurement")
            observed, bound = authenticate(state, contract, row["measurement_ref"], db=db)
            reservation = {k: row[k] for k in ("op_id", "attempt_id", "contract_ref", "request_sha256", "provider")}
            if observed["producer_kind"] == "host_collector_verified":
                ref = row.get("host_summary_ref")
                if ref is not None:
                    external_ops.read_host_summary(state, ref, db=db)
                manifest = decode_record(blobs.get_blob(state, row["manifest_sha256"], db=db))
                evidence.verify_host_summary(directory, contract, manifest, ref)
            elif "host_summary_ref" in row:
                raise ValueError("Invalid host summary reference")
            expected = index_entry(contract, reservation, observed, bound, row["artifact_sha256"], row["manifest_sha256"],
                                   host_summary_ref=row.get("host_summary_ref"))
            # Older terminal journals and their frozen prompts predate both paired fields.
            if not row.keys() & {"comparator_score", "delta_score", "host_summary_ref"}:
                expected.pop("comparator_score", None)
                expected.pop("delta_score", None)
            if canonical_json_bytes(expected) != canonical_json_bytes(row):
                raise ValueError("Measurement projection differs from the authenticated result")
            settled_prefix.append(row)
    if journal:
        raise ValueError("Measurement history omits original operations")


def verify_attempt_bindings(run: dict, receipts: dict) -> None:
    """Match journaled requests and challenge decisions to their actual, independently read invocations."""
    if not run.get("admission", {}).get("measurement_contract"):
        return
    inventory = {}
    for shot in shots(run):
        writer = receipts.get(shot["attempt_id"], {})
        if writer.get("measure_request") != {k: shot[k] for k in ("candidate_commit", "configuration_ref", "purpose")}:
            raise ValueError("Measurement differs from the original writer request")
        inventory[shot["measurement_ref"]] = shot
    for decision in run.get("decision_history", ()):
        card = decision.get("decision_card") or {}
        if card.get("kind") != "assumption_challenge":
            continue
        original = receipts.get(card["original_attempt"], {})
        fields = original.get("trial", original)
        claim = fields.get("assumption_challenge") or {}
        shot = inventory.get(card["salvageable_candidate"]["measurement_ref"])
        if (not shot or original.get("node") != decision["node"] or original.get("result_sha256") != card["original_output_sha256"]
                or original.get("verdict") != card["original_verdict"] or shot["round"] != decision["round"]
                or fields.get("salvageable_candidate") != card["salvageable_candidate"]
                or any(claim.get(k) != card[k] for k in ("subject", "contract_sha256", "claim", "requested_change"))
                or sorted({ref for ref in claim["evidence_refs"] if shot.get("control_refs", {}).get(ref) == card["subject"]})
                != card["evidence_refs"]):
            raise ValueError("Challenge differs from the original attempt or measured controls")


def update_cohort(state: State, run: dict, contract: dict, changes: list[tuple[str, dict]]) -> None:
    entries = list(shots(run))
    receipts = {row["op_id"]: row["measurement_ref"] for row in entries}
    grant = run.get("revised_contract") or run["admission"]["measurement_contract"]
    role_map = grant.get("measurement_roles")
    role_by_op = {
        row["op_id"]: (
            row["measurement_role"]
            if "measurement_role" in row
            else confirmation.resolve_measurement_role(row["configuration_ref"], role_map)
        )
        for row in entries
    }
    stats = trial_custody.evaluate_measurement_stagnation(
        (decode_record(blobs.get_blob(state, row["measurement_ref"])) for row in entries),
        admitted_contract={**contract, "authenticated_receipts": receipts},
        role_by_op=role_by_op,
    )
    previous = run.pop("stagnation_advisory", None)
    if advisory := stats.pop("stagnation_advisory"):
        run["stagnation_advisory"] = advisory
        if not previous or previous["key"] != advisory["key"]:
            changes.append(("stagnation_advisory", {"round": run["round"], **advisory}))
    run["measurement_cohort"] = stats


def inventory(run: dict, through: int, opening: dict, head: str | None) -> dict:
    """Select comparable anchors over full history before bounding the displayed tail."""
    rows = [row for entry in (*run.get("round_history", ()), run) if entry["round"] <= through
            for row in entry.get("trial_measurements", ())][:opening["count"]]
    contract = opening["contract_sha256"]
    role_map = (run.get("revised_contract") or run["admission"]["measurement_contract"]).get("measurement_roles")

    def _is_comparable_row(row: dict) -> bool:
        role = row.get("measurement_role") or confirmation.resolve_measurement_role(row["configuration_ref"], role_map)
        return confirmation.role_is_comparable(role)

    contract_comparable = [
        row for row in rows
        if row["verified_gain"] is not None
        and row["contract_sha256"] == contract
        and _is_comparable_row(row)
    ]
    comparable = [row for row in contract_comparable if row["comparator_commit"] == head]
    direction = run["admission"]["measurement_contract"]["direction"]
    best = min if direction == "at_most" else max
    wins = [row for row in comparable if row["verified_gain"]]
    memory = [row for row in contract_comparable if "peak_hbm_gib" in row]
    anchors: dict = {"best_verified_head": best(wins, key=lambda r: r["score"])["candidate_commit"] if wins else head}
    if memory:
        score_sign = 1.0 if direction == "at_most" else -1.0
        anchor = min(memory, key=lambda r: (r["peak_hbm_gib"], score_sign * r["score"]))
        anchors["memory_headroom_anchor"] = {
            **{key: anchor[key] for key in ("candidate_commit", "candidate_ref", "measurement_ref", "peak_hbm_gib", "comparator_commit") if key in anchor},
            "comparator_matches_head": anchor["comparator_commit"] == head,
        }

    # Identify up to 2 non-advancing numerical_rejected/oom commits whose raw_score or peak_hbm_gib beat incumbent.
    head_scores = [r["score"] for r in contract_comparable if r.get("candidate_commit") == head and "score" in r]
    if head_scores:
        incumbent_score: float | None = best(head_scores)
    else:
        comp_scores = [r["comparator_score"] for r in comparable if "comparator_score" in r]
        incumbent_score = comp_scores[-1] if comp_scores else None
    head_hbms = [r["peak_hbm_gib"] for r in contract_comparable if r.get("candidate_commit") == head and "peak_hbm_gib" in r]
    incumbent_hbm: float | None = min(head_hbms) if head_hbms else None

    near_miss_by_commit: dict[str, tuple[tuple[int, float, float, int], dict]] = {}
    for idx, row in enumerate(rows):
        if (
            row.get("contract_sha256") != contract
            or row.get("status") not in ("numerical_rejected", "oom")
            or row.get("verified_gain") is True
            or not row.get("candidate_ref")
            or row.get("candidate_commit") == head
        ):
            continue
        beats_score = False
        score_margin = 0.0
        if "raw_score" in row:
            baseline = (
                row["raw_comparator_score"]
                if row.get("comparator_commit") == head and "raw_comparator_score" in row
                else incumbent_score
            )
            if baseline is not None and baseline > 0:
                if direction == "at_most":
                    beats_score = row["raw_score"] < baseline
                    score_margin = (baseline - row["raw_score"]) / baseline
                else:
                    beats_score = row["raw_score"] > baseline
                    score_margin = (row["raw_score"] - baseline) / baseline
        beats_hbm = bool(
            incumbent_hbm is not None
            and "peak_hbm_gib" in row
            and row["peak_hbm_gib"] < incumbent_hbm
        )
        if not (beats_score or beats_hbm):
            continue
        rank = (
            0 if beats_score else 1,
            -score_margin if beats_score else 0.0,
            float(row["peak_hbm_gib"]) if "peak_hbm_gib" in row else float("inf"),
            -idx,
        )
        entry = {
            k: row[k]
            for k in (
                "candidate_commit", "candidate_ref", "measurement_ref", "status",
                "raw_score", "raw_comparator_score", "peak_hbm_gib", "failed_comparison",
            )
            if k in row
        }
        commit = row["candidate_commit"]
        prev = near_miss_by_commit.get(commit)
        if prev is None or rank < prev[0]:
            near_miss_by_commit[commit] = (rank, entry)
    repairable_near_miss = [
        item for _, item in sorted(near_miss_by_commit.values(), key=lambda pair: pair[0])[:2]
    ]

    window = run["admission"].get("ledger_window") or len(rows)
    keys = ("op_id", "measurement_ref", "candidate_commit", "candidate_ref", "configuration_ref", "measurement_role",
            "status", "score", "comparator_score", "delta_score", "raw_score", "raw_comparator_score",
            "peak_hbm_gib", "verified_gain", "ci_summary", "failed_comparison", "profile_summary",
            "control_refs", "warning_signatures_sha256")
    return {**opening, "reference_anchors": anchors,
            **({"repairable_near_miss": repairable_near_miss} if repairable_near_miss else {}),
            "trial_measurements": [{k: row[k] for k in keys if k in row} for row in rows[-window:]]}


def _verify_revisions(state: State, run: dict, grant: dict) -> None:
    """Recompute grading from the original bytes under exactly the operator-approved amendment."""
    decisions = [d for d in run.get("decision_history", ()) if d["action"] == "amend_contract"]
    if len(decisions) != len(run.get("contract_revisions", ())):
        raise ValueError("Contract revision without the original decision")
    for version, (decision, revision) in enumerate(zip(decisions, run.get("contract_revisions", ()), strict=True), 1):
        card = decision["decision_card"]
        ref = card["salvageable_candidate"]["measurement_ref"]
        shot = next((row for row in shots(run) if row["measurement_ref"] == ref), None)
        if (not shot or shot["contract_sha256"] != canonical_sha256(grant) or shot["round"] != decision["round"]
                or card["candidate_commit"] != shot["candidate_commit"] or card["candidate_ref"] != shot["candidate_ref"]):
            raise ValueError("Amendment differs from the held candidate")
        contract = decode_record(blobs.get_blob(state, shot["contract_ref"]))
        observed, bound = authenticate(state, contract, ref)
        response = {"assumption_challenge": {k: card[k] for k in ("subject", "contract_sha256", "claim",
                                                                    "evidence_refs", "requested_change")},
                    "salvageable_candidate": card["salvageable_candidate"]}
        challenge = trial_custody.build_challenge_decision_card(response, admitted_contract=bound, observed=observed)
        replacement = trial_custody.amended_contract(grant, card["subject"])
        grade = trial_custody.regrade(observed, bound, replacement, card["subject"])
        expected = {"measurement_ref": ref, "version": version, "action": "amend_contract",
                    "decision_id": decision["decision_id"], "challenge_sha256": card["challenge_sha256"],
                    "parent_contract_sha256": canonical_sha256(grant), "replacement_sha256": canonical_sha256(replacement),
                    "round": decision["round"], "grade": grade}
        digest = canonical_sha256(expected)
        if (not challenge or any(card.get(k) != v for k, v in challenge.items())
                or card["replacement_sha256"] != expected["replacement_sha256"]
                or revision != {**expected, "revision_sha256": digest}
                or decision["planned_events"][0]["details"].get("revision_sha256") != digest
                or decode_record(blobs.get_blob(state, digest)) != expected
                or decode_record(blobs.get_blob(state, expected["replacement_sha256"])) != replacement):
            raise ValueError("Contract amendment differs from original control or operator decision")
        grant = replacement
    if run.get("revised_contract", run["admission"]["measurement_contract"]) != grant:
        raise ValueError("Active measurement contract differs from the approved version")
