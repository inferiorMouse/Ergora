"""Commit route checkpoints, operator selections and their bound child invocations."""

import os
import time

from ergora.agents.checks import action_observations, check_operations
from ergora.agents.workflows import graph_bindings, graph_followup, graph_inputs
from ergora.evidence import agent_sources


class _UnknownFollowUp(ValueError):
    pass


class _TerminalFollowUp(ValueError):
    def __init__(self, observation):
        self.status = observation['terminal_status']
        super().__init__(f'Original follow-up {observation["id"]} reported {self.status}')


def route_decision(run, node, source):
    analyzer = node['depends_on'][0]
    artifacts = source.get('artifacts')
    choice = artifacts.get('route') if isinstance(artifacts, dict) else None
    if choice not in run.nodes[analyzer]['route_choices']:
        raise ValueError(f'Original analyzer result lacks an eligible route choice: {analyzer}')
    attempt = next(item for item in run.receipt['leaves'] if item['instance'] == analyzer)
    return graph_inputs._route_record(node, choice, attempt)


def choose_agent(run, node, record):
    run.check_active()
    if node['path'] == run.pause_before_route and record['selected'] is not None:
        record = check_route_checkpoint(run, record)
        if selects_follow_up(run, record):
            run.follow_up_output = fixed_follow_up(run, record, launch=True)
    run.receipt.setdefault('route_decisions', []).append(record)
    run.save()
    run.check_active()
    return record


def check_route_checkpoint(run, recommendation):
    run.checkpoint_sha = graph_inputs._checked_checkpoint_sha(run.receipt, recommendation)
    if run.operator_decision is not None:
        if run.recovery is None:
            raise RuntimeError("Operator decision requires recovery state")
        graph_inputs._check_operator_decision(run.operator_decision, run.checkpoint_sha, run.recovery['deadline_monotonic_ns'],
                                 run.receipt['timeout'], now_ns=time.monotonic_ns())
        selector = run.nodes[run.pause_before_route]
        return graph_inputs._decided_route(selector, recommendation, run.operator_decision,
                              fixed_follow_up=run.receipt.get('fixed_follow_up'))


def publish_route_record(run, name, record):
    raw = agent_sources.encode(record) + b'\n'
    destination = run.directory / name
    staged = run.directory / f'.{name}.pending'
    # The original coordinator lock gives each retry exclusive use of this staging path.
    staged.unlink(missing_ok=True)
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            agent_sources.sync_descriptor(stream.fileno())
        run.check_active()
        os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
    saved = agent_sources.artifact(run.directory, name, len(raw), confirm_durable=True)
    if saved != raw:
        raise agent_sources.ArtifactIdentityError('Published route record differs from its complete packet')


def accept_route_action(run, checkpoint_sha, action, branch):
    if checkpoint_sha != run.checkpoint_sha:
        raise ValueError('Select the exact original route checkpoint SHA256')
    if run.operator_decision is not None:
        if (run.operator_decision['action'], run.operator_decision.get('branch')) != (action, branch):
            raise ValueError('The original route checkpoint already has a different decision')
        return
    if run.receipt['status'] != graph_inputs._AWAITING_ROUTE:
        raise ValueError('The original graph is not awaiting a route decision')
    run.check_active()
    decision = {'schema_version': 1, 'checkpoint_sha256': checkpoint_sha, 'action': action,
                'accepted_monotonic_ns': time.monotonic_ns()}
    if action == 'select':
        decision['branch'] = branch
        graph_inputs._decided_route(run.nodes[run.pause_before_route], run.receipt['route_checkpoint']['recommendation'],
                       decision, fixed_follow_up=run.receipt.get('fixed_follow_up'))
    if run.recovery is None:
        raise RuntimeError("Route checkpoint decision requires recovery state")
    graph_inputs._check_operator_decision(decision, checkpoint_sha, run.recovery['deadline_monotonic_ns'], run.receipt['timeout'])
    publish_route_record(run, graph_inputs._ROUTE_DECISION, decision)
    run.operator_decision = decision
    run.check_active()


def selects_follow_up(run, record):
    return ('fixed_follow_up' in run.receipt and record['instance'] == run.pause_before_route
            and record['selected'] == run.receipt['fixed_follow_up']['branch'])


def fixed_follow_up(run, route, *, launch=False):
    binding = run.receipt['fixed_follow_up']
    manifest = run.directory / graph_inputs._FOLLOW_UP_MANIFEST
    selected = graph_inputs.PinnedFixedReview(binding['branch'], manifest, binding['manifest_digest'], binding['inputs'])
    checked = graph_bindings._fixed_follow_up_binding(run.composition, run.pause_before_route, selected,
                                       run.receipt['max_prompt_bytes'])
    if agent_sources.encode(checked) != agent_sources.encode(binding):
        raise ValueError('Fixed review follow-up differs from the original binding')
    check_route_checkpoint(run, run.receipt['route_checkpoint']['recommendation'])
    decision = agent_sources.sha(run.operator_decision)
    if run.operator_decision is None or run.operator_decision['action'] != 'follow-up' or route['operator_decision_sha256'] != decision:
        raise ValueError('Fixed review follow-up requires its original operator decision')
    invocation_record = graph_inputs._follow_up_invocation(
        run.receipt, run.checkpoint_sha, decision, run.result_limit - run.result_bytes)
    child_id = agent_sources.sha(invocation_record)
    child = run.directory / ('follow-up-' + child_id)
    marker = run.directory / graph_inputs._FOLLOW_UP_INVOCATION
    if os.path.lexists(marker):
        observed = agent_sources.packet(run.directory, graph_inputs._FOLLOW_UP_INVOCATION, confirm_durable=True)
        if observed != invocation_record:
            raise ValueError('Saved follow-up invocation differs from the original selected route')
    elif launch and not os.path.lexists(child):
        run.check_active()
        publish_route_record(run, graph_inputs._FOLLOW_UP_INVOCATION, invocation_record)
        run.check_active()
        check = binding['inputs']['check']
        check_operations.register_action_observers()
        action = action_observations.FixedCheckStatus(check['operation_id'], check['job_sha256'])
        status = action_observations.observe(action, run.project, run.state.root, deadline=run.deadline,
                                             stop_requested=run.stop_signalled)
        if (status['status'] != 'succeeded' or status['cleanup_confirmed'] is not True
                or status['stop_requested'] is not False
                or any(status.get(key) != value for key, value in check.items())):
            raise ValueError('Original follow-up fixed check does not support the bound review')
        run.check_active()
        selection = graph_bindings.RoundOptions(
            "standalone", run.receipt['max_prompt_bytes'], timeout=run.receipt['timeout'],
            manifest_digest=binding['manifest_digest'], recoverable=True,
        )
        run.start_graph(run.state, run.project['id'], manifest, binding['inputs'], child, selection,
                        follow_up_parent=(run, child_id, invocation_record['result_limit']))
    else:
        raise ValueError('Original follow-up child has no saved invocation')
    return read_fixed_follow_up(run, child, child_id, invocation_record)


def read_fixed_follow_up(run, child, child_id, invocation_record):
    run.check_active()
    observed, result = graph_followup._read_fixed_follow_up(run.state, run.project['id'], run.receipt, run.recovery,
                                              child, child_id, invocation_record)
    run.check_active()
    if result is None:
        if observed['terminal_status'] is not None:
            raise _TerminalFollowUp(observed)
        raise _UnknownFollowUp('Original follow-up attempt has no proven successful outcome')
    return result['document'], result['bytes']


def route_outputs(run, record):
    outputs: dict[str, dict] = {record['instance']: {'result': {'choice': record['choice']}}}
    if selects_follow_up(run, record):
        if run.follow_up_output is None:
            run.follow_up_output = fixed_follow_up(run, record)
        selected = record['selected']
        output, size = run.follow_up_output
        if size > run.result_limit - run.result_bytes:
            raise ValueError('Original follow-up exceeds the remaining graph result size')
        run.result_bytes += size
        outputs[selected] = {'result': output}
    for branch in record['skipped']:
        outputs[branch] = {'status': 'skipped'}
    return outputs
