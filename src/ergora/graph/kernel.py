"""Run ready graph nodes within the original owner's concurrency and admission limits."""

from collections import Counter
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from threading import Event
from typing import Any, Literal


def concurrency(limit: int | None, composition: dict | None = None) -> int:
    if limit is None and composition is not None:
        limit = composition["grant"]["limits"]["concurrency"]
    if type(limit) is not int or limit < 1:
        raise ValueError("Graph concurrency must be positive")
    if composition is None:
        return limit
    return min(limit, composition["grant"]["limits"]["concurrency"], composition["instances"][0]["limits"]["concurrency"])


def root_input_port(node, nodes, port):
    """Trace a forwarded input through nested scopes without resolving producer outputs."""
    binding, parent = node["inputs"][port], node["parent"]
    while "input" in binding:
        if parent == "root":
            return binding["input"]
        scope = nodes[parent]
        binding, parent = scope["inputs"][binding["input"]], scope["parent"]
    return None


@dataclass(frozen=True)
class WorkflowTool:
    provider: str
    node: dict
    prepare: Callable[..., dict]
    run: Callable[..., dict]
    result: Callable[..., dict]
    observe: Callable[..., dict]
    terminal_statuses: tuple[str, ...]
    result_status: str
    observation_field: str = "result_evidence"
    reconcile: Callable[..., dict] | None = None
    requires_shell: bool = False

    def invoke(self, state, identity, window, stopped):
        """Send one reserved operation using the original coordinator deadline."""
        deadline, remaining = window
        if remaining < 1:
            raise TimeoutError("Workflow budget exhausted before tool dispatch")
        if stopped():
            raise InterruptedError("Workflow stopped before tool dispatch")
        return self.run(state, identity, remaining, stopped, deadline=deadline)

    def finish(self, state, terminal, record_terminal):
        record_terminal(terminal)
        return self.result(state, terminal)


def resource_meter(elapsed, size, limit, round_index):
    return {"elapsed_wall_ms": round(elapsed * 1000) if elapsed is not None else None,
            "prompt_bytes": size, "prompt_headroom_bytes": limit - size if size is not None else None,
            "round_index": round_index}


@dataclass(frozen=True)
class RoundPlan:
    """Manifest-ordered instances with compiled ports, dependencies and ancestor limits."""

    instances: Sequence[dict]
    nodes: dict = field(init=False)
    children: dict = field(init=False)
    scopes: dict = field(init=False)
    order: tuple = field(init=False)
    positions: dict = field(init=False)
    prerequisites: dict = field(init=False)

    def __post_init__(self):
        nodes = {node["path"]: node for node in self.instances}
        if len(nodes) != len(self.instances):
            raise ValueError("Duplicate graph instance path")
        children: dict[str, list[str]] = {}
        scopes, deps = {}, {}
        # A path is a completion. A singleton tuple marks entry into a workflow,
        # so a dependency on a scope waits for its children without a parent cycle.
        for path, node in nodes.items():
            parent = node.get("parent")
            before = list(node.get("depends_on", ()))
            if set(before) - nodes.keys() or (parent and nodes.get(parent, {}).get("kind") != "workflow"):
                raise ValueError(f"Unknown graph dependency or parent at {path}")
            if parent:
                children.setdefault(parent, []).append(path)
                before.append((parent,))
            if node.get("kind") == "workflow":
                deps[(path,)] = before
                deps[path] = [(path,)]
            else:
                deps[path] = before
        for path, kids in children.items():
            deps[path].extend(kids)
        order = tuple(TopologicalSorter(deps).static_order())
        for key in order:
            path = key[0] if isinstance(key, tuple) else key
            node = nodes[path]
            inherited = scopes.get(node.get("parent"), ())
            if isinstance(key, tuple):
                scopes[path] = (*inherited, {"path": path, "limit": node["limits"]["concurrency"]})
            elif node.get("kind") != "workflow":
                scopes[path] = node.get("concurrency_scopes", inherited)
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "children", children)
        object.__setattr__(self, "scopes", scopes)
        object.__setattr__(self, "order", order)
        object.__setattr__(self, "positions", {p: i for i, p in enumerate(nodes)})
        object.__setattr__(self, "prerequisites", deps)

    def leaf_dependencies(self) -> dict[str, list[str]]:
        """Collapse joins and scopes to original producers, preserving manifest order."""
        leaves = {p for p, n in self.nodes.items() if n.get("kind") in ("agent", "tool")}
        sources, result = {}, {}
        for key in self.order:
            # A join exports its own producers. The enclosing entry gate is
            # needed to start work, but does not grant access to extra evidence.
            before = self.children.get(key, self.prerequisites[key])
            if self.nodes.get(key, {}).get("kind") == "join":
                before = self.nodes[key]["depends_on"]
            paths = {p for dependency in before for p in sources[dependency]}
            if key in leaves:
                result[key] = sorted(paths, key=self.positions.__getitem__)
                paths = {key}
            sources[key] = paths
        return result

    def blocked_by(self, failures):
        """Propagate causes over the same scope and dependency edges as execution."""
        causes = {}
        for key in self.order:
            paths = {p for dependency in self.prerequisites[key] for p in causes.get(dependency, ())}
            if key in failures:
                if paths:
                    raise ValueError(f"Blocked Workflow leaf has an original branch failure: {key}")
                paths.add(key)
            if paths:
                causes[key] = sorted(paths)
        return {p: causes[p] for p in self.nodes if p in causes and p != "root"}

    def affected(self, start: str) -> set[str]:
        if start not in self.nodes:
            raise ValueError(f"revise_from must select an admitted leaf: {start!r}")
        return set(self.blocked_by({start}))

    def retry_selection(self, states):
        """Reopen only terminal failures. Never retain a result downstream of a retry."""
        retry = [n for p, n in self.nodes.items() if states[p]["status"] in ("failed", "cancelled", "timed_out")]
        retained = [n for p, n in self.nodes.items() if states[p]["status"] == "completed"]
        completed = {node["path"] for node in retained}
        if any(set(node.get("depends_on", ())) - completed for node in retained):
            raise ValueError("Cannot retain completed dependents of an unfinished leaf")
        return retry, retained

    def unavailable_outputs(self, blocked):
        unavailable = {}
        for name, binding in self.nodes["root"]["outputs"].items():
            producer = "root/" + binding.get("node", "")
            if producer in blocked:
                unavailable[name] = {"producer": producer, "blocked_by": blocked[producer]}
        return unavailable


@dataclass(frozen=True)
class RoundControl:
    status: Literal["continue", "paused", "stopped", "failed"] = "continue"
    reason: str | None = None
    path: str | None = None


@dataclass(frozen=True)
class Ticket:
    path: str
    payload: Any


@dataclass(frozen=True)
class NodeEffects:
    """Named port values (including selected/skipped branches) and newly blocked paths."""

    outputs: dict[str, dict] = field(default_factory=dict)
    blocked: Collection[str] = ()
    control: RoundControl = RoundControl()
    waiting: Collection[str] = ()


@dataclass(frozen=True)
class Reservation:
    tickets: Sequence[Ticket] = ()
    effects: NodeEffects = field(default_factory=NodeEffects)


class SubmissionUncertain(OSError):
    """The coordinator lost the executor reply. Inspect the original operation ID."""


@dataclass(frozen=True)
class Outcome:
    read: Callable[[], Any]
    sent: bool = True
    draining: bool = False
    completed_before_fence: bool = False
    cause: BaseException | None = None

    def result(self):
        return self.read()


def first_failure(nodes, states):
    """Prefer an original failure to collateral cancellations, in manifest order."""
    cancelled = None
    for node in nodes:
        status = states[node["path"]]["status"]
        if status in ("failed", "timed_out"):
            return node
        if status == "cancelled" and cancelled is None:
            cancelled = node
    return cancelled


def resolve_ports(path, inputs, bindings, completed):
    def resolve(binding):
        if "input" in binding:
            return inputs[binding["input"]]
        return completed[path + "/" + binding["node"]][binding["output"]]

    return {name: {field: resolve(source) for field, source in binding["fields"].items()}
            if "fields" in binding else resolve(binding) for name, binding in bindings.items()}


@dataclass
class RoundFrame:
    """Verified state for one round. Release a path from waiting to resume its branch."""

    inputs: dict
    concurrency: int
    completed: dict[str, dict] = field(default_factory=dict)
    blocked: set[str] = field(default_factory=set)
    opened: dict[str, dict] = field(init=False)
    active: dict[Future, Ticket] = field(default_factory=dict, init=False)

    fence: Event = field(default_factory=Event, init=False)
    preferred_agent: str | None = None
    waiting: set[str] = field(default_factory=set)

    @classmethod
    def resume(cls, plan, states, capacity):
        """Restore completed leaf paths without treating cursor position as proof."""
        _, retained = plan.retry_selection(states)
        return cls({}, capacity, {node["path"]: {} for node in retained})

    def released(self, path):
        return path in self.completed and path not in self.waiting

    def reachable(self, node):
        path = node["path"]
        return (path not in self.waiting and path not in self.completed and path not in self.opened
                and (not node.get("parent") or node["parent"] in self.opened)
                and all(map(self.released, node.get("depends_on", ())))
                and not any(dep in self.blocked for dep in node.get("depends_on", ())))

    def __post_init__(self):
        self.opened = {} if "root" in self.completed else {"root": self.inputs}
        for path in self.blocked:
            self.completed.setdefault(path, {"status": "blocked"})

    def block(self, path):
        self.blocked.add(path)
        self.completed.setdefault(path, {"status": "blocked"})

    def bind(self, node):
        parent = node.get("parent")
        return resolve_ports(parent, self.opened[parent], node["inputs"], self.completed) if parent else {}

    def open_structure(self, node):
        path = node["path"]
        if node["kind"] == "join":
            self.completed[path] = {"result": {dep: self.completed[dep] for dep in node["depends_on"]}}
        else:
            self.opened[path] = self.bind(node)

    def close_scope(self, plan, path):
        children = plan.children.get(path, ())
        if path in self.completed or path not in plan.nodes or not all(map(self.released, children)):
            return False
        node = plan.nodes[path]
        inputs = self.opened.pop(path)
        bindings = node["outputs"]
        if any(child in self.blocked for child in children):
            if path != "root" or "completion" not in node:
                self.block(path)
                return True
            bindings = {name: src for name, src in bindings.items() if path + "/" + src.get("node", "") not in self.blocked}
        self.completed[path] = resolve_ports(path, inputs, bindings, self.completed)
        return True

    def progress(self, plan):
        """Open and close each reachable scope once in dependency order."""
        for key in plan.order:
            entering = isinstance(key, tuple)
            path = key[0] if entering else key
            if path in self.completed:
                continue
            node = plan.nodes[path]
            if path in self.opened:
                if not entering:
                    self.close_scope(plan, path)
            elif node.get("parent") in self.blocked or any(dep in self.blocked for dep in node.get("depends_on", ())):
                self.block(path)
            elif (entering or node.get("kind") == "join") and self.reachable(node):
                self.open_structure(node)

    @property
    def active_paths(self):
        return {ticket.path for ticket in self.active.values()}

    def frontier(self, plan):
        self.progress(plan)
        active = self.active_paths
        return (node for node in plan.instances if node["path"] not in active and self.reachable(node))

    def ready(self, plan):
        active = self.active_paths
        occupied = Counter(scope["path"] for path in active if plan.nodes[path].get("kind") != "verify-evidence"
                           for scope in plan.scopes[path])
        reader = any(plan.nodes[path].get("kind") == "verify-evidence" for path in active)
        slots = self.concurrency - len(active) + int(reader)
        ready = []
        for node in self.frontier(plan):
            path = node["path"]
            if node.get("kind") == "agent" and self.preferred_agent not in (None, path):
                continue
            if node.get("kind") == "verify-evidence":
                if reader:
                    continue
                reader = True
            else:
                scopes = plan.scopes[path]
                if slots <= 0 or any(occupied[s["path"]] >= s["limit"] for s in scopes):
                    continue
                slots -= 1
                occupied.update(s["path"] for s in scopes)
            ready.append((node, self.bind(node)))
        return ready


@dataclass(frozen=True)
class RoundExit:
    status: Literal["complete", "paused", "stopped", "failed", "unresolved"]
    outputs: dict | None = None
    path: str | None = None
    reason: str | None = None


@dataclass
class _RoundCoordinator:
    plan: RoundPlan
    frame: RoundFrame
    reserve: Callable
    dispatch: Callable
    settle: Callable
    control: Callable
    decision: RoundControl = RoundControl()
    unsent: list[Ticket] = field(default_factory=list)

    submitting: Ticket | None = None

    def observe(self, signal):
        if signal.status in ("stopped", "failed"):
            self.frame.fence.set()
        # STOP wins even if a fenced worker reports failure later. Break ties
        # in declaration order so worker completion timing cannot choose the cause.
        if signal.status != "continue":
            priority = ("stopped", "failed", "paused", "continue")
            def rank(control):
                return priority.index(control.status), self.plan.positions.get(control.path, len(self.plan.positions))
            self.decision = min(self.decision, signal, key=rank)

    def apply(self, effects):
        self.frame.completed.update(effects.outputs)
        self.frame.waiting.update(effects.waiting)
        for path in effects.blocked:
            self.frame.block(path)
        self.observe(effects.control)

    def collect(self):
        active = self.frame.active
        while finished := [future for future in active if future.done()]:
            for future in finished:
                ticket = active.pop(future)
                self.apply(self.settle(ticket, Outcome(future.result)))
                if (self.decision.status == "continue" and ticket.path not in self.frame.completed
                        and ticket.path not in self.frame.waiting):
                    raise ValueError(f"Round ticket settled without a completion, block or checkpoint: {ticket.path}")

    def step(self, reader, workers):
        self.observe(self.control())
        self.collect()
        if self.decision.status != "continue":
            return False
        ready = self.frame.ready(self.plan)
        if not ready:
            return False
        batch = self.reserve(ready)
        self.unsent.extend(batch.tickets)
        paths = {node["path"] for node, _ in ready}
        booked = {ticket.path for ticket in batch.tickets}
        if len(booked) != len(batch.tickets) or booked - paths:
            raise ValueError("Reservation contains a duplicate or inadmissible graph ticket")
        self.apply(batch.effects)
        if batch.tickets:
            # Recheck settlements and STOP after durable publication, before releasing the batch.
            for ticket in batch.tickets:
                self.collect()
                self.observe(self.control())
                self.submit(ticket, reader, workers)
        return bool(batch.tickets or batch.effects.blocked or batch.effects.outputs or batch.effects.waiting)

    def submit(self, ticket, reader, workers):
        if self.decision.status == "continue":
            pool = reader if self.plan.nodes[ticket.path].get("kind") == "verify-evidence" else workers
            self.submitting = ticket
            self.unsent.remove(ticket)
            self.frame.active[pool.submit(self.dispatch, ticket, self.frame.fence.is_set)] = ticket
            self.submitting = None
        else:
            self.apply(self.settle(ticket, Outcome(lambda: None, sent=False)))
            self.unsent.remove(ticket)


def _join_pool(pool, futures, fence):
    interrupted = False
    while True:
        try:
            pool.shutdown()
            # A signal can interrupt a thread join before the worker has returned.
            wait(futures)
            return interrupted
        except KeyboardInterrupt:
            interrupted = True
            fence.set()


def _lost_submission():
    raise SubmissionUncertain("Executor submission interrupted before the future was recorded")


def _drain(coordinator, before_fence, error):
    frame, settle = coordinator.frame, coordinator.settle
    pending = coordinator.submitting
    if pending is not None and not any(ticket is pending for ticket in frame.active.values()):
        try:
            settle(pending, Outcome(_lost_submission, draining=True, cause=error))
        except (Exception, KeyboardInterrupt):
            if error is None:
                raise
    interrupted = False
    for ticket in coordinator.unsent:
        if ticket is pending:
            continue
        settle(ticket, Outcome(lambda: None, sent=False, draining=True, cause=error))
    for future, ticket in tuple(frame.active.items()):
        del frame.active[future]
        try:
            settle(ticket, Outcome(future.result, draining=True, completed_before_fence=future in before_fence, cause=error))
        except KeyboardInterrupt:
            interrupted = True
        except Exception:
            if error is None:
                raise
    return interrupted


def run_window(capacity: int, coordinator: _RoundCoordinator) -> None:
    """Backfill until no admissible nodes or active workers remain, joining both lanes on every exit."""
    frame = coordinator.frame
    workers = ThreadPoolExecutor(max_workers=concurrency(capacity), thread_name_prefix="ergora-leaf")
    reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ergora-evidence")
    fence = frame.fence
    error = None
    before_fence = set()
    try:
        while True:
            if coordinator.step(reader, workers):
                continue
            if not frame.active:
                break
            wait(frame.active, timeout=.05, return_when=FIRST_COMPLETED)
    except BaseException as exc:
        error = exc
        if isinstance(exc, Exception) and not isinstance(exc, TimeoutError):
            before_fence = {future for future in frame.active if future.done()}
        fence.set()
        raise
    finally:
        interrupted = _join_pool(reader, frame.active, fence)
        interrupted |= _join_pool(workers, frame.active, fence)
        interrupted |= _drain(coordinator, before_fence, error)
        if interrupted and error is None:
            raise KeyboardInterrupt


def run_round(  # noqa: PLR0913, RUF100 - public hook signature
    plan: RoundPlan, frame: RoundFrame, *,
    reserve: Callable[[Sequence[tuple[dict, dict]]], Reservation],
    dispatch: Callable[[Ticket, Callable[[], bool]], Any],
    settle: Callable[[Ticket, Outcome], NodeEffects],
    control: Callable[[], RoundControl],
) -> RoundExit:
    """Interpret one frozen round, updating the supplied in-memory frame.

    Reserve receives scope-admissible nodes and their named inputs in manifest order.
    Dispatch runs each published ticket on a worker. Settle runs on the coordinator
    and reads the original result or exception through Outcome.result(). An unsent
    ticket has sent=False. Pause drains workers, while stop and failure fence them.
    """
    coordinator = _RoundCoordinator(plan, frame, reserve, dispatch, settle, control)
    run_window(frame.concurrency, coordinator)
    return _round_exit(plan, frame, coordinator.decision)


def _round_exit(plan, frame, decision) -> RoundExit:
    if decision.status != "continue":
        return RoundExit(decision.status, path=decision.path, reason=decision.reason)
    if frame.waiting:
        return RoundExit("paused", path=next(path for path in plan.nodes if path in frame.waiting))
    missing = next((path for path in plan.nodes if path not in frame.completed), None)
    if missing is not None and "root" not in frame.completed:
        return RoundExit("unresolved", path=missing, reason="No runnable workflow node remains")
    root = plan.nodes.get("root", {})
    if "root" in frame.blocked or (not root and frame.blocked):
        blocked = next((path for path in plan.nodes if path in frame.blocked and path != "root"), "root")
        return RoundExit("failed", path=blocked, reason=f"Workflow output blocked by {blocked}")
    outputs = frame.completed.get("root", {})
    unavailable = root.get("outputs", {}).keys() - outputs.keys() - set(root.get("completion", {}).get("optional_outputs", ()))
    if unavailable:
        return RoundExit("failed", path="root", reason="Required workflow outputs unavailable: " + ", ".join(sorted(unavailable)))
    return RoundExit("complete", outputs)
