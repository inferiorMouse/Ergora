"""Reserve and settle standalone nodes with the shared round coordinator."""

import os
import time
import uuid
from functools import partial
from sqlite3 import Error as StateError

from ergora.agents import run_inspection, runs
from ergora.agents.attempts import run_admission
from ergora.agents.tools import workflow_tools
from ergora.agents.workflows import graph_inputs, graph_routes, graph_verification
from ergora.agents.workflows import packaging_consultation as packaging
from ergora.agents.workflows.flow_map import FlowMapBlocked, flow_map_producers
from ergora.definitions import workflows
from ergora.evidence import agent_sources
from ergora.graph import kernel
from ergora.runtime import budget_clock
from ergora.storage.assets import write_atomic_bytes


class _GraphRun:
    def __init__(self, state, project, composition, directory, receipt, deadline, codex_config, stop_requested, fixed_review,
                 *, start_graph, ownership):
        self.start_graph = start_graph
        self.state, self.project = state, project
        self.composition = composition
        self.leaf_inputs = graph_inputs.GraphLeafInputs.from_receipt(composition, receipt)
        self.plan = kernel.RoundPlan(composition['instances'])
        self.nodes = self.plan.nodes
        self.directory, self.receipt, self.deadline = directory, receipt, deadline
        self.codex_config = codex_config
        self.stop_requested = stop_requested
        self.frame = kernel.RoundFrame(receipt['inputs'], kernel.concurrency(None, composition))
        self.stop = self.frame.fence
        self.result_bytes = 0
        self.leaf_started = {}
        self.completed = self.frame.completed
        self.blocked = self.frame.blocked
        completion = self.nodes['root'].get('completion', {})
        self.continuing_branches = set(completion.get('continue_after_failure', ()))
        self.branch_failures = set()
        self.unavailable_outputs = {}
        self.leaf_task_hashes = {}
        self.flow_map_producers = flow_map_producers(self.nodes)
        self.flow_map_producer_paths = set(self.flow_map_producers.values())
        self.fixed_review = fixed_review
        self.recovery, self.lock_fd = ownership
        self.result_limit = self.recovery['result_limit'] if self.recovery is not None else graph_inputs.RESULT_LIMIT
        self.unreserved = None
        self.check_before_send = False
        self.resumed_wait = None
        self.pause_before_route = receipt.get('pause_before_route')
        self.route_checkpoint = None
        self.checkpoint_sha = None
        self.operator_decision = None
        self.follow_up_output = None
        self.packaging_selection = receipt.get('packaging_consultation')
        self.packaging_request = None
        self.recovered_packaging_reply: tuple[dict, dict] | None = None

    def save(self):
        self.check_owner()
        write_atomic_bytes(self.directory / 'run.json', graph_inputs.bounded_json(self.receipt, graph_inputs._RECEIPT_LIMIT) + b'\n')
        if self.recovery is not None:
            agent_sources.sync_directory_chain(self.directory.parent)

    def stop_signalled(self):
        return self.stop.is_set() or (self.stop_requested is not None and self.stop_requested())

    def recovery_clock_expired(self):
        return self.recovery is not None and budget_clock.remaining(self.recovery['clock'], self.receipt['timeout']) <= 0

    def should_stop(self):
        return self.stop_signalled() or self.recovery_clock_expired()

    def operation_stop(self):
        if 'follow_up_parent' in self.receipt:
            return self.stop_signalled()
        return self.should_stop()

    def check_active(self):
        self.check_owner()
        if self.stop_signalled():
            self.fence_stop()
            raise KeyboardInterrupt
        if time.monotonic() >= self.deadline or self.recovery_clock_expired():
            raise TimeoutError('The original workflow deadline expired')

    def fence_stop(self):
        if self.recovery is not None and not (self.directory / 'stop.json').exists():
            self.check_owner()
            graph_inputs._write_recovery_record(self.directory, 'stop.json', {'status': 'cancelled'})

    def check_owner(self):
        if self.recovery is not None:
            lock = self.directory / '.owner.lock'
            if graph_inputs._owner_identity(lock.stat(follow_symlinks=False)) != self.recovery['owner_identity']:
                raise ValueError('The original graph owner lock was replaced')

    def check_reservations(self, names, leaves):
        witnesses = {name for name in names if name.startswith('reservation-')}
        expected = {f'reservation-{index}.json' for index in range(1, len(leaves) + 1)}
        if witnesses != expected:
            raise ValueError('Saved graph reservation witnesses differ from graph progress')
        for sequence, attempt in enumerate(leaves, 1):
            self.check_active()
            graph_inputs._check_reservation(self.directory, self.receipt, sequence, attempt)

    def check_leaf_admission(self):
        self.check_active()
        if self.result_bytes >= self.result_limit:
            raise ValueError('Workflow has no remaining result bytes')

    def reserve_leaf(self, node, task):
        self.check_leaf_admission()
        path = node['path']
        if self.packaging_selection is not None and path == self.packaging_selection['recipient']:
            if self.packaging_request is None:
                raise RuntimeError("Packaging selection requires an original packaging request")
            source = self.packaging_request['authority']['original_requester']
            requester = next(attempt for attempt in self.receipt['leaves'] if attempt['run_id'] == source['run_id'])
            observed = run_inspection.inspect_run(self.state, self.project['id'], requester['run_id'],
                                        max_result_bytes=self.result_limit)
            self.confirm_packaging_source(requester, observed)
            marker = self.directory / packaging.REQUEST
            if os.path.lexists(marker):
                packaging.verify(self.directory, packaging.REQUEST, self.packaging_request, durable=True)
            else:
                graph_routes.publish_route_record(self, packaging.REQUEST, self.packaging_request)
        limit = self.receipt['max_prompt_bytes']
        mode = graph_inputs._leaf_mode(path, self.receipt.get('leaf_bindings'), self.receipt.get('mode', 'text-only'))
        options = {}
        graph_inputs._apply_leaf_binding_options(self.receipt, path, options)
        try:
            task_bytes = graph_inputs.bounded_json(task, limit)
            request, _ = self.leaf_inputs.compile(path, task_bytes)
            run_admission.preflight_graph_leaf(
                node, self.codex_config, binding=options.get('binding_override'),
                allow_provider_switch=bool(options.get('allow_provider_switch')), mode=mode,
                prompt_bytes=request['prompt_bytes'],
            )
        finally:
            self.check_active()
        source = self.directory / f"input-{len(self.receipt['leaves']) + 1}"
        if self.unreserved is None:
            prepared = self.leaf_inputs.prepare(self.directory/'manifest', path, task_bytes, source, self.receipt['manifest_digest'])
        else:
            prepared = self.leaf_inputs.reconstruct(source, path, task)
            if (path, prepared['digest']) != self.unreserved:
                raise ValueError('Unreserved graph input changed before its original leaf was dispatched')
            self.unreserved = None
        if self.fixed_review is not None:
            gate, = self.nodes[node['parent']]['depends_on']
            options['_fixed_check_proof'] = self.completed[gate]['result']
        flow_map_producer = path in self.flow_map_producer_paths
        if 'route_choices' in node or flow_map_producer:
            options['result_schema'] = graph_inputs.leaf_result_schema(node, flow_map_producer=flow_map_producer)
        if flow_map_producer:
            options['_allow_omitted_response'] = True
        self.check_leaf_admission()
        run_id = uuid.uuid4().hex if self.recovery is None else graph_inputs._recovery_run_id(self.receipt, path)
        attempt = {'instance': path, 'run_id': run_id, 'input_digest': prepared['digest'], 'status': 'attempted'}
        self.receipt['leaves'].append(attempt)
        try:
            if self.recovery is not None:
                # Keep immutable pre-send identity even if progress is restored from an older snapshot.
                sequence = len(self.receipt['leaves'])
                graph_inputs._write_recovery_record(self.directory, f'reservation-{sequence}.json',
                                       graph_inputs._reservation_witness(self.receipt, sequence, attempt))
            self.save()
            self.check_before_send = True
        except BaseException:
            attempt['status'] = 'not_dispatched'
            raise
        self.leaf_started[run_id] = (time.monotonic(), request['prompt_bytes'])
        invoke = partial(runs.run_input, self.state, self.project['id'], source, self.receipt['timeout'],
            mode=mode,
            codex_config=self.codex_config, deadline=self.deadline, input_digest=prepared['digest'], run_id=attempt['run_id'],
            expected_revision=self.project['revision'], stop_requested=self.operation_stop,
            _execution_origin="standalone_graph", **options)
        return kernel.Ticket(path, (attempt, invoke))

    def finish_leaf(self, future, attempt):
        path = attempt['instance']
        started = self.leaf_started.pop(attempt['run_id'], None)
        if started is not None:
            elapsed = max(0.0, time.monotonic() - started[0])
            self.receipt.setdefault('resource_meter', {})[path] = kernel.resource_meter(
                elapsed, started[1], self.receipt['max_prompt_bytes'], 1)
        try:
            job = future.result()
        except (OSError, ValueError, RecursionError, KeyboardInterrupt, StateError) as error:
            # The caller can lose the outcome after the original owner stored it.
            try:
                job = agent_sources.record(self.state, self.project['id'], attempt['run_id'])
                if (job['kind'] != 'composition-agent-run' or job.get('input_digest') != attempt['input_digest']
                        or job['status'] in ('preparing', 'running')):
                    raise ValueError('No matching terminal Agent outcome')
            except (OSError, ValueError, KeyError, StateError):
                attempt['status'] = 'unknown'
                raise error from None
        attempt.update(status=job['status'], result_sha256=job.get('result_sha256'))
        if job['status'] != 'succeeded':
            if job['status'] == 'timed_out':
                raise TimeoutError(f'Workflow leaf reached its deadline: {path}')
            if job['status'] == 'cancelled':
                raise KeyboardInterrupt
            if (path in self.continuing_branches and not self.stop.is_set()
                    and job['status'] == 'failed' and graph_inputs._ordinary_exit_code(job.get('returncode'))):
                observed = run_inspection.inspect_run(self.state, self.project['id'], attempt['run_id'])
                original = observed['run']
                failure = graph_inputs._original_branch_failure(observed, attempt, self.nodes[path], self.receipt)
                if (failure is None or agent_sources.encode(original)
                        != agent_sources.encode({key: job.get(key) for key in original})):
                    raise ValueError(f'Workflow leaf lacks matching original ordinary failure evidence: {path}')
                return self.record_branch_failure(attempt, failure)
            raise ValueError(f'Workflow leaf {path} reported {job["status"]}')
        remaining = self.result_limit - self.result_bytes
        if remaining <= 0:
            raise ValueError('Workflow has no remaining result bytes')
        observed = run_inspection.inspect_run(self.state, self.project['id'], attempt['run_id'], max_result_bytes=remaining)
        result = observed['result']
        if not result['available']:
            if self.block_profile_result(self.nodes[path], attempt, observed):
                return self.completed[path]
            raise ValueError(f'Workflow leaf {path} cannot supply its original result within the remaining {remaining} bytes: '
                             + result['error'])
        if (not graph_inputs._matches_original_leaf(observed, attempt, self.nodes[path], self.receipt)
                or result['sha256'] != attempt['result_sha256']):
            raise ValueError(f'Original workflow leaf evidence is unavailable: {path}')
        self.result_bytes += result['bytes']
        if path in self.flow_map_producer_paths:
            self.leaf_task_hashes[path] = observed['input']['request']['task_sha256']
        if self.packaging_selection is not None and path == self.packaging_selection['recipient']:
            self.accept_packaging_reply(attempt, observed)
        return {'result': result['document']}

    def block_profile_result(self, node, attempt, observed, *, sequence=None):
        """Drain independent work after a checked profile run loses its output."""
        path = node['path']
        recorded = attempt.get('profile_result_block')
        saved = None
        if sequence is not None:
            marker = f'profile-result-block-{sequence}.json'
            if not os.path.lexists(self.directory / marker):
                if recorded is None:
                    # Reconstruct existing authority before resuming; later leaves may already be reserved.
                    return False
                raise ValueError(f'Saved profile result block is missing its original witness: {path}')
            saved = agent_sources.packet(self.directory, marker, confirm_durable=True)
            if not isinstance(saved, dict) or (recorded is not None and saved.get('result') != recorded):
                raise ValueError(f'Saved profile result block differs from its original witness: {path}')
        result = observed['result']
        missing = result.get('state') in ('missing', 'mismatch')
        if saved is None and not missing:
            return False
        identity = graph_inputs._profile_result_identity(observed, attempt, node, self.receipt)
        if identity is None and saved is None:
            return False
        self.check_active()
        if saved is not None:
            block = graph_inputs._profile_result_block_shape(saved.get('result'))
            if (identity != {key: block[key] for key in ('run_sha256', 'result_sha256')}
                    or saved != {**graph_inputs._reservation_witness(self.receipt, sequence, attempt), 'result': block}):
                raise ValueError(f'Profile result block differs from its original attempt: {path}')
        else:
            if identity is None:
                raise RuntimeError(f"Profile attempt identity is required for {path}")
            block = {'state': result['state'], **identity}
            if self.recovery is not None:
                sequence = next(index for index, leaf in enumerate(self.receipt['leaves'], 1) if leaf is attempt)
                graph_inputs._write_recovery_record(self.directory, f'profile-result-block-{sequence}.json',
                                       {**graph_inputs._reservation_witness(self.receipt, sequence, attempt), 'result': block})
        attempt.update(status='succeeded', result_sha256=block['result_sha256'], profile_result_block=block)
        self.frame.block(path)
        return True

    def record_branch_failure(self, attempt, failure):
        self.check_active()
        path = attempt['instance']
        attempt.update(status='failed', result_sha256=None, original_failure=failure)
        self.branch_failures.add(path)
        self.blocked.add(path)
        return {'status': 'failed'}


    def flow_map_task(self, node, original, result):
        path = self.flow_map_producers.get(node['path'])
        if path is None or not isinstance(result, dict) or result.keys() != {path}:
            raise FlowMapBlocked('unverified-producer')
        produced = result[path]
        if not isinstance(produced, dict) or produced != self.completed.get(path):
            raise FlowMapBlocked('unverified-producer')
        attempt = next((row for row in self.receipt['leaves'] if row['instance'] == path), None)
        if attempt is None or attempt['status'] != 'succeeded' or attempt.get('result_sha256') is None:
            raise FlowMapBlocked('unverified-producer')
        producer = {key: attempt[key] for key in ('instance', 'run_id', 'input_digest', 'result_sha256')}
        return self.leaf_inputs.flow_map_task(node['path'], original, produced['result'],
                                              self.leaf_task_hashes.get(path), producer)

    def agent_task(self, node, ports):
        task = ports['task']
        if self.packaging_selection is not None:
            if node['path'] == self.packaging_selection['requester']:
                return packaging.requester_task(task, self.packaging_selection)
            if node['path'] == self.packaging_selection['recipient']:
                route = next(item for item in self.receipt['route_decisions'] if item['instance'] == self.pause_before_route)
                handoff = packaging.PackagingHandoff(task, graph_inputs._recovery_run_id(self.receipt, node['path']))
                self.packaging_request = packaging.request(self.receipt, route, self.checkpoint_sha, self.recovery, handoff)
                return packaging.task(self.packaging_request)
        if 'required_flow_map' in node:
            return self.flow_map_task(node, task, self.frame.opened[node['parent']][node['required_flow_map']])
        return task

    def confirm_packaging_source(self, attempt, observed):
        self.check_active()
        path = attempt['instance']
        result = graph_inputs._recover_agent_result(observed, self.nodes[path], attempt, self.receipt)
        sequence = next(index for index, leaf in enumerate(self.receipt['leaves'], 1) if leaf is attempt)
        graph_inputs._check_reservation(self.directory, self.receipt, sequence, attempt)
        prepared = workflows.inspect_input(self.directory / f'input-{sequence}', material=True)
        if prepared['digest'] != attempt['input_digest']:
            raise agent_sources.ArtifactIdentityError('Packaging graph input differs from its original reservation')
        run_inspection.confirm_original_input(prepared, active=self.check_active)
        run_inspection.confirm_original_result(self.state, observed, active=self.check_active)
        return result['document']

    def accept_packaging_reply(self, attempt, observed):
        self.check_active()
        result = self.confirm_packaging_source(attempt, observed)
        expected = packaging.reply(self.packaging_request, attempt, result)
        marker = self.directory / packaging.REPLY
        if os.path.lexists(marker):
            packaging.verify(self.directory, packaging.REPLY, expected, durable=True)
        else:
            graph_routes.publish_route_record(self, packaging.REPLY, expected)
        self.check_active()
        if expected['status'] == 'rejected':
            raise ValueError('Packaging consultation rejected the original recipient reply: ' + expected['reason'])
        return result

    def record_flow_map_block(self, path, error, *, original=None):
        record = {'instance': path, 'reason': str(error), 'producer': error.producer}
        if original is None:
            self.receipt.setdefault('flow_map_blocks', []).append(record)
        elif original != record:
            raise ValueError(f'Saved FlowMap block differs from its original artifact: {path}')
        self.frame.block(path)


    def reserve_tool(self, node):
        path = node['path']
        binding = self.receipt['tool_bindings'][path]
        tool = workflow_tools.resolve(node['capability'])
        if self.deadline - time.monotonic() < 1:
            raise TimeoutError('Workflow budget exhausted before tool dispatch')
        record = {'instance': path, **binding, 'operation_id': uuid.uuid4().hex, 'status': 'attempted'}
        identity = workflow_tools.operation_identity(
            self.project['id'], self.project['revision'], binding['intent'], record['operation_id'],
        )
        def invoke():
            window = self.deadline, self.deadline - time.monotonic()
            try:
                return tool.invoke(self.state, identity, window, self.stop_signalled)
            except RuntimeError as error:
                raise ValueError(str(error)) from error

        ticket = kernel.Ticket(path, ((tool, record), invoke))
        self.receipt.setdefault('tool_runs', []).append(record)
        try:
            self.save()
            return ticket
        except BaseException:
            # The core cannot submit a reservation whose publication never returned.
            record['status'] = 'not_dispatched'
            raise

    def complete_tool(self, node, tool, record, terminal, *, draining=False):
        def record_terminal(value):
            record['status'] = value['status']
            self.save()
            self.check_active()

        if draining:
            record['status'] = terminal['status']
            self.save()
            return
        result = tool.finish(self.state, terminal, record_terminal)
        self.check_active()
        record['result_sha256'] = agent_sources.sha(result)
        self.completed[node['path']] = {'result': result}

    def reconcile_tool(self, node, tool, attempt):
        identity = workflow_tools.operation_identity(self.project['id'], self.project['revision'],
                                                     attempt['intent'], attempt['operation_id'])
        port = kernel.root_input_port(node, self.nodes, 'request')
        request = self.receipt['inputs'][port]
        attempt['status'] = 'unknown'
        observed = (tool.reconcile(self.state, identity, request, cancel=True) if tool.reconcile is not None
                    else tool.observe(self.state, identity, request))
        if observed['native_status'] in tool.terminal_statuses:
            attempt['status'] = observed['native_status']

    def reconcile_unsettled_jobs(self):
        for attempt in self.receipt.get('tool_runs', []):
            tool = workflow_tools.resolve(attempt['capability'])
            if attempt['status'] == 'attempted' and tool.reconcile is not None:
                try:
                    self.reconcile_tool(self.nodes[attempt['instance']], tool, attempt)
                except (OSError, ValueError, StateError):
                    # Keep the original failure and an unknown status if native proof is unavailable.
                    attempt['status'] = 'unknown'

    def reserve_node(self, ready):
        node, ports = ready[0]
        path, kind = node['path'], node['kind']
        if kind == 'agent':
            try:
                task = self.agent_task(node, ports)
            except FlowMapBlocked as error:
                self.record_flow_map_block(path, error)
                self.save()
                return kernel.Reservation(effects=kernel.NodeEffects(blocked=[path]))
            ticket = self.reserve_leaf(node, task)
            self.frame.preferred_agent = None
        elif kind == 'tool':
            ticket = self.reserve_tool(node)
        elif kind == 'verify-fixed-check':
            record, attempt = graph_verification.prepare_verification(self, path, ports['source'])
            read = partial(graph_verification.read_verification, self, ports['source'], attempt)
            ticket = kernel.Ticket(path, ((record, attempt), read))
        elif kind == 'choose-agent':
            ticket = kernel.Ticket(path, (None, partial(graph_routes.route_decision, self, node, ports['source'])))
        else:
            raise ValueError(f'Unsupported standalone workflow node: {path}')
        return kernel.Reservation([ticket])

    def settle_node(self, ticket, outcome):
        path = ticket.path
        node = self.nodes[path]
        kind = node['kind']
        record, _ = ticket.payload
        if not outcome.sent:
            if kind == 'agent':
                record['status'] = 'not_dispatched'
            elif kind == 'tool':
                record[1]['status'] = 'not_dispatched'
            elif kind == 'verify-fixed-check':
                record[0]['status'] = 'cancelled'
            return kernel.NodeEffects()
        if kind == 'choose-agent':
            if outcome.draining:
                return kernel.NodeEffects()
            recommendation = outcome.result()
            if path == self.pause_before_route and recommendation['selected'] is not None and self.operator_decision is None:
                self.route_checkpoint = graph_inputs._route_checkpoint_record(self.receipt, recommendation)
                return kernel.NodeEffects(waiting=[path])
            return kernel.NodeEffects(graph_routes.route_outputs(self, graph_routes.choose_agent(self, node, recommendation)))
        if kind == 'agent':
            try:
                output = self.finish_leaf(outcome, record)
            finally:
                if outcome.draining and record['status'] == 'attempted':
                    record['status'] = 'unknown'
        elif kind == 'tool':
            tool, attempt = record
            try:
                terminal = outcome.result()
            except kernel.SubmissionUncertain:
                self.reconcile_tool(node, tool, attempt)
            else:
                self.complete_tool(node, tool, attempt, terminal, draining=outcome.draining)
            output = self.completed.get(path, {})
        else:
            output = graph_verification.finish_verification(self, record, outcome)
        self.save()
        return kernel.NodeEffects({path: output})

    def workflow(self):
        if self.recovered_packaging_reply is not None:
            attempt, observed = self.recovered_packaging_reply
            result = self.accept_packaging_reply(attempt, observed)
            self.completed[attempt['instance']] = {'result': result}
        if self.unreserved:
            self.frame.preferred_agent = self.unreserved[0]

        def control():
            if self.check_before_send:
                self.check_before_send = False
                self.check_leaf_admission()
            self.check_active()
            return kernel.RoundControl()

        def dispatch(ticket, stop_requested):
            return ticket.payload[1]()

        result = kernel.run_round(self.plan, self.frame, reserve=self.reserve_node,
                                  dispatch=dispatch, settle=self.settle_node, control=control)
        if result.status == 'paused':
            self.receipt['route_checkpoint'] = self.route_checkpoint
            return None
        if result.status == 'failed' and self.blocked and not self.branch_failures:
            lost_profile = next((leaf['instance'] for leaf in self.receipt['leaves'] if 'profile_result_block' in leaf), None)
            if lost_profile:
                raise ValueError(f'Workflow leaf {lost_profile} cannot supply its original result')
            raise ValueError('Required training FlowMap evidence blocked a dependent Agent')
        if result.status != 'complete':
            raise ValueError(result.reason)
        if self.branch_failures:
            self.unavailable_outputs = self.plan.unavailable_outputs(self.plan.blocked_by(self.branch_failures))
        return result.outputs
