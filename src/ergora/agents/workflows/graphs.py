"""Freeze, launch and resume standalone workflow graphs."""

import json
import os
import shutil
import tempfile
import time
from collections import deque
from contextlib import ExitStack, suppress
from pathlib import Path
from sqlite3 import Error as StateError

from ergora.agents import run_inspection
from ergora.agents.workflows import (
    graph_bindings,
    graph_execution,
    graph_inputs,
    graph_recovery,
    graph_routes,
    graph_verification,
)
from ergora.agents.workflows import packaging_consultation as packaging
from ergora.agents.workflows.flow_map import FlowMapBlocked
from ergora.configuration import validation as contracts
from ergora.definitions import agents, workflows
from ergora.evidence import agent_sources, surface_facts
from ergora.runtime import budget_clock
from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS
from ergora.storage.assets import fsync_tree, is_link, publish_directory
from ergora.storage.state import State, resolve_home


def _execute_graph(run):
    receipt = run.receipt
    try:
        outputs = run.workflow()
        if outputs is not None:
            graph_inputs.bounded_json(outputs, run.result_limit)
        run.check_active()
        if outputs is None:
            receipt['status'] = graph_inputs._AWAITING_ROUTE
        else:
            receipt.update(status='succeeded', outputs=outputs)
            if run.unavailable_outputs:
                receipt['unavailable_outputs'] = run.unavailable_outputs
    except InterruptedError as error:
        receipt.update(status='cancelled' if run.stop_signalled() else 'failed', error=str(error))
    except TimeoutError as error:
        receipt.update(status='timed_out', error=str(error))
    except KeyboardInterrupt:
        run.fence_stop()
        receipt.update(status='cancelled', error='Workflow interrupted')
    except graph_routes._UnknownFollowUp:
        raise
    except graph_routes._TerminalFollowUp as error:
        if error.status == 'cancelled':
            run.fence_stop()
        receipt.update(status=error.status, error=str(error))
    except (OSError, ValueError, RecursionError, StateError) as error:
        receipt.update(status='failed', error=str(error))
    if receipt['status'] in ('cancelled', 'failed', 'timed_out'):
        run.reconcile_unsettled_jobs()
    run.save()
    with suppress(Exception):
        if surface_facts.has_queue_capacity():
            by_instance = {item["instance"]: item for item in receipt.get("leaves", ()) if isinstance(item, dict) and item.get("instance")}
            tool_by_instance = {item["instance"]: item for item in receipt.get("tool_runs", ()) if isinstance(item, dict) and item.get("instance")}
            route_by_instance = {item["instance"]: item for item in receipt.get("route_decisions", ()) if isinstance(item, dict) and item.get("instance")}
            verify_by_instance = {item["instance"]: item for item in receipt.get("verification_reads", ()) if isinstance(item, dict) and item.get("instance")}
            pause_route = receipt.get("pause_before_route")
            graph_status = receipt.get("status", "unknown")
            nodes_summary = []
            for node in run.composition.get("instances", ()):
                path = node["path"]
                kind = node["kind"]
                if kind == "workflow":
                    continue
                if kind == "tool":
                    tool_rec = tool_by_instance.get(path)
                    nodes_summary.append({
                        "node": path,
                        "role": "tool",
                        "kind": "tool",
                        "status": tool_rec["status"] if tool_rec else "not_recorded",
                        "attempt_id": tool_rec.get("operation_id") if tool_rec else None,
                    })
                elif kind == "choose-agent":
                    if path in route_by_instance:
                        route_status = "succeeded"
                    elif graph_status == graph_inputs._AWAITING_ROUTE and path == pause_route:
                        route_status = graph_inputs._AWAITING_ROUTE
                    else:
                        route_status = "not_recorded"
                    nodes_summary.append({
                        "node": path,
                        "role": "choose-agent",
                        "kind": "choose-agent",
                        "status": route_status,
                        "attempt_id": None,
                    })
                elif kind == "verify-fixed-check":
                    vrec = verify_by_instance.get(path)
                    if vrec is None:
                        vstatus = "not_recorded"
                    elif vrec.get("status") == "validated":
                        vstatus = "succeeded"
                    else:
                        vstatus = str(vrec.get("status") or "unknown")
                    nodes_summary.append({
                        "node": path,
                        "role": "verify-fixed-check",
                        "kind": "verify-fixed-check",
                        "status": vstatus,
                        "attempt_id": None,
                    })
                elif kind == "join":
                    nodes_summary.append({
                        "node": path,
                        "role": "join",
                        "kind": "join",
                        "status": "succeeded" if path in run.completed else "not_recorded",
                        "attempt_id": None,
                    })
                else:
                    leaf_rec = by_instance.get(path)
                    nodes_summary.append({
                        "node": path,
                        "role": node.get("role") or kind,
                        "kind": kind,
                        "status": leaf_rec["status"] if leaf_rec else "not_recorded",
                        "attempt_id": leaf_rec["run_id"] if leaf_rec else None,
                    })
            tool_summary = [
                {
                    "node": item.get("instance"),
                    "capability": item.get("capability"),
                    "status": item.get("status", "unknown"),
                }
                for item in receipt.get("tool_runs", ())
            ]
            root_ref = receipt.get("root") or {}
            project_id = receipt["project"]
            # Stable launch identity invariant across pause/resume of the same graph run.
            graph_run_id = agent_sources.sha({
                "manifest_digest": receipt.get("manifest_digest"),
                "project": project_id,
                "directory": str(run.directory.resolve()),
            })[:32]
            state_root = run.state.root
            frozen_payload = {
                "workflow_id": root_ref.get("id"),
                "workflow_version": root_ref.get("version"),
                "manifest_digest": receipt.get("manifest_digest"),
                "status": graph_status,
                "nodes": nodes_summary,
                "tool_runs": tool_summary,
                "leaf_run_ids": [item["run_id"] for item in receipt.get("leaves", ()) if item.get("run_id")],
            }

            def _publish_graph_fact(
                root: Path = state_root,
                proj: str = project_id,
                rid: str = graph_run_id,
                payload: dict = frozen_payload,
            ) -> None:
                surface_facts.write_standalone_fact(root, project=proj, kind="graph", run_id=rid, payload=payload)

            surface_facts.enqueue_best_effort(_publish_graph_fact)
    return receipt


def run_graph(state: State, project_id: str, manifest: Path, manifest_digest: str, inputs: dict, directory: Path,
              max_prompt_bytes: int, timeout: int, *, codex_config: Path | None = None, stop_requested=None,
              recoverable=False, pause_before_route: str | None = None, fixed_follow_up: graph_inputs.PinnedFixedReview | None = None,
              packaging_consultation=False, backend_overrides: dict | None = None,
              use_project_bindings: bool = False,
              allow_provider_switch: bool = False, backend_reason: str | None = None, allowed_tools=(),
              mode: str = 'text-only') -> dict:
    """Run a bounded, dependency-ready read-only graph with no resubmission through this entry."""
    selection = graph_bindings.RoundOptions(
        "standalone", max_prompt_bytes, mode=mode, timeout=timeout, manifest_digest=manifest_digest,
        recoverable=recoverable, pause_before_route=pause_before_route, codex_config=codex_config,
        packaging_consultation=packaging_consultation, fixed_follow_up=fixed_follow_up,
        backend_overrides=backend_overrides, use_project_bindings=use_project_bindings,
        allow_provider_switch=allow_provider_switch, backend_reason=backend_reason, allowed_tools=tuple(allowed_tools or ()),
    )
    return _launch(state, project_id, manifest, inputs, directory, selection, stop_requested=stop_requested)


def _launch(state, project_id, manifest, inputs, directory, selection: graph_bindings.RoundOptions, *,
            stop_requested=None, follow_up_parent=None):
    timeout, recoverable = selection.timeout, selection.recoverable
    manifest_digest, codex_config = selection.manifest_digest, selection.codex_config
    max_prompt_bytes, fixed_follow_up = selection.max_prompt_bytes, selection.fixed_follow_up
    pause_before_route = selection.pause_before_route
    deadline = time.monotonic() + timeout
    recovery = None
    if recoverable:
        if follow_up_parent is None:
            deadline_ns = time.monotonic_ns() + timeout * 1_000_000_000
            recovery = {'schema_version': 2, 'clock': budget_clock.authorize(timeout), 'deadline_monotonic_ns': deadline_ns,
                        'result_limit': graph_inputs.RESULT_LIMIT}
        else:
            parent, _, child_limit = follow_up_parent
            parent.check_active()
            recovery = {'schema_version': 2, 'clock': parent.recovery['clock'],
                        'deadline_monotonic_ns': parent.recovery['deadline_monotonic_ns'], 'result_limit': child_limit}
            graph_recovery._check_recovery_result_limit(recovery)

            def _follow_up_stop():
                return os.path.lexists(parent.directory / 'stop.json') or parent.stop_signalled()

            stop_requested = _follow_up_stop
        deadline = graph_recovery._graph_deadline(recovery, timeout)
    project = state.project(project_id)
    if follow_up_parent is not None and project['revision'] != follow_up_parent[0].project['revision']:
        raise ValueError('Project changed before original follow-up admission')
    checked = workflows.inspect_manifest(manifest, material=True)
    if checked['digest'] != manifest_digest:
        raise ValueError('Workflow manifest differs from the explicitly selected digest')
    composition = checked['composition']
    bound = graph_bindings.bind_round_options(composition, inputs, selection, native=(state, project))
    encoded_inputs, fixed_review, options = bound.encoded_inputs, bound.fixed_review, bound.receipt_options
    if fixed_review is not None:
        inputs = json.loads(encoded_inputs)
    directory = directory.expanduser().absolute()
    manifest = Path(checked['path'])
    if directory.exists() or directory.is_symlink():
        raise ValueError('Choose a new workflow directory; the original run is retained')
    assets = [agents.library(state.root).store, workflows.library(state.root).store, manifest]
    if any(directory.resolve().is_relative_to(path.resolve()) for path in assets):
        raise ValueError('Workflow execution directory cannot be inside immutable source assets')
    receipt = {'schema_version': 1, 'kind': 'standalone-workflow-run', 'status': 'incomplete',
               'project': project_id, 'project_revision': project['revision'], 'root': composition['root'],
               'manifest_digest': manifest_digest, 'inputs': inputs, 'timeout': timeout,
               'max_prompt_bytes': max_prompt_bytes, 'leaves': [], 'formal_execution_authorized': False}
    if pause_before_route is not None:
        receipt['pause_before_route'] = pause_before_route
    receipt.update(options)
    if bound.tool_bindings:
        receipt['tool_bindings'] = bound.tool_bindings
    if follow_up_parent is not None:
        receipt['follow_up_parent'] = follow_up_parent[1]
    if recovery is not None:
        directory = directory.resolve()
        receipt['inputs'] = inputs = json.loads(encoded_inputs)
        recovery.update(directory=str(directory), state_home=str(state.root.resolve()),
                        authority_sha256=graph_inputs._graph_authority_sha(receipt))
    directory.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as owner:
        lock_fd = None
        with tempfile.TemporaryDirectory(prefix='.workflow-run-', dir=directory.parent) as temporary:
            staged = Path(temporary)/'run'
            staged.mkdir(mode=0o700)
            if recovery is not None:
                lock = graph_inputs._enter_owner(owner, staged / '.owner.lock')
                lock_fd = lock.fileno()
                recovery['owner_identity'] = graph_inputs._owner_identity(os.fstat(lock_fd))
                receipt['recovery_sha256'] = agent_sources.sha(recovery)
                graph_inputs._write_recovery_record(staged, 'recovery.json', recovery)
            shutil.copytree(manifest, staged/'manifest', symlinks=True, copy_function=workflows.copy_input_member)
            fsync_tree(staged / 'manifest')
            if workflows.inspect_manifest(staged/'manifest')['digest'] != manifest_digest:
                raise ValueError('Workflow manifest changed while freezing the run')
            if fixed_follow_up is not None:
                target = staged / graph_inputs._FOLLOW_UP_MANIFEST
                shutil.copytree(fixed_follow_up.manifest, target, symlinks=True, copy_function=workflows.copy_input_member)
                if workflows.inspect_manifest(target)['digest'] != fixed_follow_up.manifest_digest:
                    raise ValueError('Fixed review follow-up manifest changed while freezing the run')
            run = graph_execution._GraphRun(state, project, composition, staged, receipt, deadline, codex_config, stop_requested,
                            fixed_review, start_graph=_launch, ownership=(recovery, lock_fd))
            run.check_active()
            run.save()
            publish_directory(staged, directory)
        run.directory = directory
        if recoverable:
            agent_sources.sync_directory_chain(directory)
        return _execute_graph(run)


def resume_graph(home: Path | None, project_id: str, directory: Path, manifest_digest: str, *, stop_requested=None,
                 route_checkpoint: str | None = None, route_action: str | None = None,
                 route_branch: str | None = None) -> dict:
    """Continue only the original, unexpired graph after verifying all its saved attempts."""
    if route_checkpoint is not None or route_action is not None or route_branch is not None:
        contracts.validate(route_checkpoint, contracts.COMPOSITION_MANIFEST['$defs']['digest'], 'Route checkpoint SHA256')
        if route_action not in graph_inputs._ROUTE_ACTIONS:
            raise ValueError('Select follow-up, finish or select for the original route checkpoint')
        if route_action == 'select' and (not isinstance(route_branch, str) or not route_branch):
            raise ValueError('The select action requires an exact route branch')
        if route_action != 'select' and route_branch is not None:
            raise ValueError('Only the select action accepts a route branch')
    directory = directory.expanduser().resolve()
    state_home = resolve_home(home)
    lock = directory / '.owner.lock'
    if is_link(lock) or not lock.is_file():
        raise ValueError('Select an original recoverable graph directory')
    with ExitStack() as owner:
        original_lock = graph_inputs._enter_owner(owner, lock)
        _, receipt = graph_recovery._read_graph_receipt(project_id, directory, manifest_digest)
        if 'follow_up_parent' in receipt:
            raise ValueError('Resume a bound child through its original parent graph')
        if receipt.get('status') not in ('incomplete', graph_inputs._AWAITING_ROUTE) or os.path.lexists(directory / 'stop.json'):
            raise ValueError('A terminal or explicitly stopped graph cannot resume')
        if {'outputs', 'unavailable_outputs', 'error'} & receipt.keys():
            raise ValueError('Saved graph progress differs from the supported incomplete recovery state')
        if any(field not in receipt for field in graph_inputs._RECOVERY_FIELDS):
            raise ValueError('Saved recovery is missing original graph authority')
        recovery = agent_sources.packet(directory, 'recovery.json')
        graph_recovery._check_recovery_authority(receipt, recovery, directory, state_home, graph_inputs._owner_identity(os.fstat(original_lock.fileno())))
        contracts.validate(receipt['timeout'], {'type': 'integer', 'minimum': 1, 'maximum': MAX_AGENT_WALL_SECONDS}, 'Receipt workflow timeout')
        contracts.validate(receipt['max_prompt_bytes'], contracts.COMPOSITION_INPUT['properties']['max_prompt_bytes'],
                           'Receipt input byte limit')
        graph_recovery._check_recovery_result_limit(recovery)
        deadline = graph_recovery._graph_deadline(recovery, receipt['timeout'])
        state = State(state_home, read_only=True)
        project = state.project(project_id)
        if type(receipt['project_revision']) is not int or receipt['project_revision'] != project['revision']:
            raise ValueError('Project revision differs from the original graph authorization')
        checked = workflows.inspect_manifest(directory / 'manifest', material=True)
        if checked['digest'] != manifest_digest or receipt['root'] != checked['manifest']['root']:
            raise ValueError('Saved graph manifest differs from the receipt or explicitly selected digest')
        composition, inputs = checked['composition'], receipt['inputs']
        if 'pause_before_route' in receipt:
            graph_inputs._check_route_pause(composition, receipt['pause_before_route'], True)
        graph_bindings._graph_inputs(composition, inputs, receipt['max_prompt_bytes'], recoverable=True,
                      leaf_bindings=receipt.get('leaf_bindings'), mode=receipt.get('mode', 'text-only'))
        if ('packaging_consultation' in receipt and receipt['packaging_consultation']
                != packaging.binding(composition, inputs, receipt['pause_before_route'], admit=False)):
            raise ValueError('Saved packaging consultation differs from its original selection')
        graph_inputs._verify_sources(composition, inputs)
        fixed_review = graph_inputs._fixed_review_context(composition, inputs, manifest_digest)
        run = graph_execution._GraphRun(state, project, composition, directory, receipt, deadline, None, stop_requested, fixed_review,
                        start_graph=_launch, ownership=(recovery, original_lock.fileno()))
        try:
            restored = graph_verification.restore_fixed_read(run, inputs)
            recover(run)
            graph_verification.recheck_fixed_read(run, restored)
            if state.project(project_id)['revision'] != project['revision']:
                raise ValueError('Project revision changed during graph recovery')
            run.check_active()
            if route_checkpoint is not None:
                graph_routes.accept_route_action(run, route_checkpoint, route_action, route_branch)
        except KeyboardInterrupt:
            run.fence_stop()
            raise
        if receipt['status'] == graph_inputs._AWAITING_ROUTE and run.operator_decision is None:
            return receipt
        run.state = State(state_home)
        receipt['status'] = 'incomplete'
        run.save()
        return _execute_graph(run)


def recover_leaf(run, node, attempt, prepared, sequence):
    path, run_id = node['path'], attempt.get('run_id')
    if run_id != graph_inputs._recovery_run_id(run.receipt, path) or attempt.get('input_digest') != prepared['digest']:
        raise ValueError(f'Saved Agent reservation differs from its original identity: {path}')
    status = attempt.get('status')
    continuing = path in run.continuing_branches
    if status not in ('attempted', 'succeeded') and not (continuing and status == 'failed'):
        raise ValueError(f'Graph recovery is blocked by the prior {status!r} Agent attempt: {path}')
    remaining = run.result_limit - run.result_bytes
    if remaining <= 0:
        raise ValueError('Original leaves exceed the graph result capacity')
    observed = run_inspection.inspect_run(run.state, run.project['id'], run_id, max_result_bytes=remaining)
    if continuing and observed['run']['status'] == 'failed' and status in ('attempted', 'failed'):
        failure = graph_inputs._original_branch_failure(observed, attempt, node, run.receipt)
        saved_failure_matches = (agent_sources.encode(attempt.get('original_failure')) == agent_sources.encode(failure)
                                 if status == 'failed' else 'original_failure' not in attempt)
        if (failure is None or attempt.get('result_sha256') is not None
                or not saved_failure_matches):
            raise ValueError(f'Graph recovery requires matching original ordinary failure evidence: {path}')
        run.completed[path] = run.record_branch_failure(attempt, failure)
        return
    if status == 'failed' or 'original_failure' in attempt:
        raise ValueError(f'Saved branch failure differs from the original Agent outcome: {path}')
    if run.block_profile_result(node, attempt, observed, sequence=sequence):
        return
    result = graph_inputs._recover_agent_result(observed, node, attempt, run.receipt)
    flow_map_producer = path in run.flow_map_producer_paths
    agents.validate_result(result['document'], graph_inputs.leaf_result_schema(node, flow_map_producer=flow_map_producer),
                               allow_omitted_response=flow_map_producer)
    run.result_bytes += result['bytes']
    attempt.update(status='succeeded', result_sha256=result['sha256'])
    if path in run.flow_map_producer_paths:
        run.leaf_task_hashes[path] = prepared['request']['task_sha256']
    if run.packaging_selection is not None and path == run.packaging_selection['recipient']:
        run.recovered_packaging_reply = (attempt, observed)
        return
    run.completed[path] = {'result': result['document']}


def recover(run):
    agent_nodes = {path: node for path, node in run.nodes.items() if node['kind'] == 'agent'}
    selectors = {path: node for path, node in run.nodes.items() if node['kind'] == 'choose-agent'}
    decisions = deque(graph_inputs._observed_attempts(run.receipt, 'route_decisions', selectors))
    leaves = graph_inputs._observed_attempts(run.receipt, 'leaves', agent_nodes, required=True)
    reserved = {item['instance'] for item in leaves}
    names = {entry.name for entry in run.directory.iterdir()}
    checkpoint_saved = 'route_checkpoint' in run.receipt
    if ((((run.receipt['status'] == graph_inputs._AWAITING_ROUTE or graph_inputs._ROUTE_DECISION in names) and not checkpoint_saved))
            or (checkpoint_saved and run.pause_before_route is None)):
        raise ValueError('Saved graph progress is missing original route checkpoint authority')
    if checkpoint_saved and run.receipt['status'] == 'incomplete' and graph_inputs._ROUTE_DECISION not in names:
        raise ValueError('Saved graph progress is missing the original operator decision')
    if graph_inputs._ROUTE_DECISION in names:
        run.operator_decision = agent_sources.packet(run.directory, graph_inputs._ROUTE_DECISION, confirm_durable=True)
        if not isinstance(run.operator_decision, dict):
            raise ValueError('Saved operator decision is invalid')
    run.check_reservations(names, leaves)
    expected_slots = {f'input-{index}' for index in range(1, len(leaves) + 1)}
    next_slot = f'input-{len(leaves) + 1}'
    slots = {name for name in names if name.startswith('input-')}
    if slots not in (expected_slots, expected_slots | {next_slot}):
        raise ValueError('Saved graph input slots differ from the original reservations')
    original_blocks = graph_inputs._flow_map_blocks(run.receipt, run.nodes)

    def advance_progress():
        while True:
            run.check_active()
            frontier = {node['path']: node for node in run.frame.frontier(run.plan)}
            if decisions:
                record = decisions[0]
                if selector := frontier.get(record['instance']):
                    source = run.frame.bind(selector)['source']
                    expected = graph_routes.route_decision(run, selector, source)
                    authority = 'analyzer result'
                    if selector['path'] == run.pause_before_route and expected['selected'] is not None:
                        expected = graph_routes.check_route_checkpoint(run, expected)
                        if run.operator_decision is None:
                            raise ValueError('Saved route depends on a missing original operator decision')
                        authority = 'operator decision'
                    if agent_sources.encode(record) != agent_sources.encode(expected):
                        raise ValueError(f'Saved route decision differs from its original {authority}: {selector["path"]}')
                    decisions.popleft()
                    run.completed.update(graph_routes.route_outputs(run, expected))
                    continue
            for gated in frontier.values():
                if 'required_flow_map' not in gated:
                    continue
                path = gated['path']
                try:
                    run.agent_task(gated, run.frame.bind(gated))
                except FlowMapBlocked as error:
                    run.record_flow_map_block(path, error, original=original_blocks.pop(path, None))
                    break
                if path in original_blocks:
                    raise ValueError(f'Saved FlowMap block has no matching original artifact failure: {path}')
            else:
                return frontier

    def task_at(path):
        node = advance_progress().get(path)
        if node is None or node['kind'] != 'agent':
            raise ValueError(f'Saved graph input is unreachable through its original dependencies: {path}')
        task = run.agent_task(node, run.frame.bind(node))
        if run.packaging_selection is not None and path == run.packaging_selection['recipient']:
            packaging.verify(run.directory, packaging.REQUEST, run.packaging_request, durable=True)
        return task

    for sequence, attempt in enumerate(leaves, 1):
        path = attempt['instance']
        prepared = run.leaf_inputs.reconstruct(run.directory / f'input-{sequence}', path, task_at(path))
        recover_leaf(run, agent_nodes[path], attempt, prepared, sequence)
    frontier = advance_progress()
    if original_blocks:
        raise ValueError('Saved FlowMap block is unreachable from its original producer')
    if decisions:
        raise ValueError(f'Saved route decision is unreachable through its original dependencies: {decisions[0]["instance"]}')
    if checkpoint_saved and run.checkpoint_sha is None:
        selector = frontier.get(run.pause_before_route)
        if selector is None:
            raise ValueError('Saved route checkpoint is unreachable through its original dependencies')
        source = run.frame.bind(selector)['source']
        graph_routes.check_route_checkpoint(run, graph_routes.route_decision(run, selector, source))
    for path in agent_nodes.keys() - reserved:
        run.check_active()
        if agent_sources.run_id_exists(run.state, graph_inputs._recovery_run_id(run.receipt, path)):
            raise ValueError(f'An Agent run ID is already recorded outside the graph reservations: {path}')
    if next_slot in slots:
        source = run.directory / next_slot
        path = workflows.inspect_input(source)['request']['instance']
        prepared = run.leaf_inputs.reconstruct(source, path, task_at(path))
        run.unreserved = (path, prepared['digest'])
    if packaging.REPLY in names and run.recovered_packaging_reply is None:
        raise ValueError('Saved packaging reply has no verified original recipient attempt')
