"""Review dependencies and input port projections for a frozen workflow graph."""

import json
from graphlib import CycleError, TopologicalSorter

from ergora.definitions.graph_contracts import RouteBlocked


def require_root_task(instances: dict, leaf: dict) -> None:
    """A direct stage leaf consumes no unexecuted sibling data or control edge."""
    node, port, visited = leaf, 'task', set()
    while True:
        if (node['path'] in visited or set(node['inputs']) != {port} or node['depends_on']
                or 'input' not in node['inputs'][port]):
            raise RouteBlocked(node['path'], 'Composition leaf requires a direct root task input')
        visited.add(node['path'])
        port = node['inputs'][port]['input']
        if node['parent'] is None:
            if port != 'task':
                raise RouteBlocked(node['path'], 'Composition leaf must resolve to the root task input')
            return
        node = instances[node['parent']]


class ReviewDAG:
    """Derive one selected subtree without persisting a second execution graph."""

    def __init__(self, graph: dict, selected: str):
        self._instances = {item['path']: item for item in graph['instances']}
        self._selected = selected
        self._aliases = {}
        if selected not in self._instances:
            raise RouteBlocked(selected, 'Unknown selected stage subtree')
        root = self._instances[selected]
        if root['kind'] != 'workflow' or set(root['inputs']) != {'task'} or len(root['outputs']) != 1:
            raise RouteBlocked(selected, 'Review DAG requires one task input and one terminal output')
        self.members = {path: item for path, item in sorted(self._instances.items())
                        if item['kind'] == 'agent' and path.startswith(selected + '/')}
        if not self.members:
            raise RouteBlocked(selected, 'Review DAG requires reviewer leaves')
        self._validate_reviewers()
        self._validate_task_input(root)
        completed = self._completed_reviewers()
        self.predecessors = {path: tuple(sorted(completed[path] - {path})) for path in self.members}
        self.terminal = self._terminal_join(root, completed)

    def _validate_reviewers(self) -> None:
        for leaf in self.members.values():
            if leaf['role'] != 'reviewer':
                raise RouteBlocked(leaf['path'], 'Stage DAG leaf has the wrong role')
            if (leaf['permissions']['write']
                    or leaf['permissions']['shell'] or leaf['permissions']['network']):
                raise RouteBlocked(leaf['path'], 'Stage DAG requires read-only leaves without shell or network')
        scopes = {}
        for leaf in self.members.values():
            for scope in leaf['concurrency_scopes']:
                if (not isinstance(scope['path'], str) or type(scope['limit']) is not int or scope['limit'] < 1
                        or scopes.setdefault(scope['path'], scope['limit']) != scope['limit']):
                    raise ValueError('Review DAG concurrency scopes must have consistent positive limits')

    def _validate_task_input(self, root: dict) -> None:
        # Ancestors outside the selected subtree supply only the original task;
        # their other children are not part of this formal review stage.
        node, port = root, 'task'
        while True:
            origin = node['inputs'][port]
            if node['depends_on']:
                raise RouteBlocked(node['path'], 'Selected review DAG cannot depend on unexecuted external nodes')
            if 'input' not in origin:
                raise RouteBlocked(node['path'], 'Review input must project the root task')
            port = origin['input']
            if node['parent'] is None:
                if port != 'task':
                    raise RouteBlocked(node['path'], 'Selected review DAG must resolve to the root task')
                return
            node = self._instances[node['parent']]

    def _completed_reviewers(self) -> dict[str, frozenset[str]]:
        selected = self._selected
        nodes = {path: item for path, item in self._instances.items()
                 if path == selected or path.startswith(selected + '/')}
        children = {path: set() for path in nodes}
        for path, node in nodes.items():
            if path != selected:
                children[node['parent']].add(path)
        dependencies = {}
        for path, node in nodes.items():
            if node['kind'] == 'join' and (node['join'] != 'all' or not node['depends_on']):
                raise RouteBlocked(path, 'Review DAG requires nonempty all-joins')
            dependencies[path] = self._activation(path) | (children[path] if node['kind'] == 'workflow' else set())
            for dependency in dependencies[path]:
                if dependency not in nodes:
                    raise RouteBlocked(path, 'Stage control dependencies must stay inside its selected subtree')
        try:
            order = tuple(TopologicalSorter(dependencies).static_order())
        except CycleError as error:
            raise ValueError('Review DAG contains a dependency cycle') from error
        completed = {}
        for path in order:
            leaves = {path} if nodes[path]['kind'] == 'agent' else set()
            for dependency in dependencies[path]:
                leaves.update(completed[dependency])
            completed[path] = frozenset(leaves)
        return completed

    def _terminal_join(self, root: dict, completed: dict[str, frozenset[str]]) -> str:
        selected = self._selected
        output = next(iter(root['outputs']))
        terminal = self._resolve(selected, output, 'output')
        if terminal == 'task' or self._instances[terminal.rsplit('#', 1)[0]]['kind'] != 'join':
            raise RouteBlocked(selected, 'Review DAG terminal output must project an explicit all-join')
        origin = root['outputs'][output]
        if ('node' not in origin
                or completed[selected + '/' + origin['node']] != self.members.keys()):
            raise RouteBlocked(selected, 'Review DAG all-join must cover every reviewer, including serial predecessors')
        return terminal

    def _inside(self, path):
        if path != self._selected and not path.startswith(self._selected + '/'):
            raise ValueError('Review DAG port or dependency refers outside the selected subtree')
        if path not in self._instances:
            raise ValueError('Review DAG refers to an unknown instance')
        return self._instances[path]

    def _activation(self, path):
        """A leaf also waits for dependencies of each enclosing workflow call."""
        dependencies = set()
        while path != self._selected:
            node = self._inside(path)
            dependencies.update(node['depends_on'])
            path = node['parent']
        return dependencies

    def _resolve(self, path, port, direction):
        """Follow aliases iteratively; valid long DAGs must not use Python recursion."""
        visited = set()
        key = direction, path, port
        while key not in self._aliases:
            if key in visited:
                raise ValueError('Review DAG contains a port alias cycle')
            visited.add(key)
            direction, path, port = key
            node = self._inside(path) if direction == 'output' else self._instances[path]
            if port not in node[direction + 's']:
                raise ValueError('Review DAG refers to an unknown ' + direction + ' port')
            if direction == 'output' and node['kind'] != 'workflow':
                value = path + '#' + port
                break
            origin = node[direction + 's'][port]
            if direction == 'output':
                key = (('input', path, origin['input']) if 'input' in origin
                       else ('output', path + '/' + origin['node'], origin['output']))
            elif 'input' not in origin:
                key = 'output', node['parent'] + '/' + origin['node'], origin['output']
            elif node['parent'] is None:
                value = 'task'
                break
            else:
                key = 'input', node['parent'], origin['input']
        else:
            value = self._aliases[key]
        for alias in visited:
            self._aliases[alias] = value
        return value

    def input_ports(self, member: str) -> dict:
        """Return a shared value table and the exact required review producers.

        Values contain original instance addresses, never model-supplied paths
        or recursively expanded audit text. Runtime owners add verified bytes.
        """
        leaf = self.members[member]
        bindings = {port: self._resolve(member, port, 'input') for port in leaf['inputs']}
        allowed = set(self.predecessors[member])
        return self._port_table(bindings, allowed)

    def terminal_sources(self) -> set:
        """Trace actual output data, including the inputs of its Agent producers."""
        pending = self._port_table({'result': self.terminal}, set(self.members))['sources']
        sources = set()
        while pending:
            path = pending.pop()
            if path not in sources:
                sources.add(path)
                pending.extend(self.input_ports(path)['sources'])
        return sources

    def _port_table(self, bindings, allowed):
        values, sources, pending, used = {}, set(), list(bindings.values()), 0
        while pending:
            address = pending.pop()
            if address in values:
                continue
            if address == 'task':
                value = {'kind': 'task'}
            else:
                path, port = address.rsplit('#', 1)
                node = self._inside(path)
                if node['kind'] == 'agent':
                    value = {'kind': 'review-result', 'instance': path}
                    sources.add(path)
                else:
                    outputs = {dependency: {name: self._resolve(dependency, name, 'output')
                                             for name in self._instances[dependency]['outputs']}
                               for dependency in node['depends_on']}
                    value = {'kind': 'all-join', 'instance': path, 'outputs': outputs}
                    pending.extend(source for ports in outputs.values() for source in ports.values())
            used += len(json.dumps({address: value}, ensure_ascii=False, allow_nan=False).encode('utf-8'))
            if used > 1_000_000:
                raise ValueError('Complete review port table exceeds 1,000,000 bytes')
            values[address] = value
        if not sources <= allowed:
            raise ValueError('Review DAG input requires an unfinished review producer')
        return {'bindings': bindings, 'values': dict(sorted(values.items())), 'sources': sorted(sources)}
