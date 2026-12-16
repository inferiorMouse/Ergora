"""Execute a frozen workflow case against a metered model and original tool fixtures."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from ergora.agents.workflows import graph_bindings, graph_inputs
from ergora.definitions import agents
from ergora.graph import kernel
from ergora.storage.assets import canonical_sha256


class _LeafAllowance(Protocol):
    tokens: int

    def invoke(self, send: Callable[[dict], dict], request: dict) -> dict: ...


class ReplayBudget(Protocol):
    tokens: int
    deadline: float

    def reserve(self, tokens: int) -> _LeafAllowance: ...


@dataclass(frozen=True)
class ReplayRequest:
    budget: ReplayBudget
    limits: dict


def run_case(manifest, case, directory, request: ReplayRequest, *, send: Callable[[dict], dict]) -> dict:
    replay = _Replay(manifest, case, request.budget, request.limits, send=send)
    directory.mkdir()
    result = kernel.run_round(replay.plan, replay.frame, reserve=replay.reserve, dispatch=replay.dispatch,
                              settle=replay.settle, control=replay.control)
    if result.status != "complete":
        raise ValueError("Replay did not reach the complete workflow outputs")
    graph_inputs.bounded_json(result.outputs, graph_inputs.RESULT_LIMIT)
    return {"status": "completed", "outputs": result.outputs, "leaves": replay.leaves,
            **({"tools": replay.tools} if replay.tools else {})}


@dataclass(frozen=True)
class _LeafTicket:
    request: dict
    payload: dict
    allowance: _LeafAllowance


class _Replay:
    """Own the frame, metered reservations and result capacity for one case."""

    def __init__(self, manifest, case, budget, limits, *, send):
        self.budget = budget
        self.limits = limits
        self.send = send
        composition = manifest["composition"]
        self.prompt_limit = limits["max_prompt_bytes"]
        inputs = case["ports"] if "ports" in case else {"task": case["task"]}
        bound = graph_bindings.bind_round_options(composition, inputs, graph_bindings.RoundOptions(
            "replay", self.prompt_limit, max_concurrency=limits["max_concurrency"], fixtures=limits["tool_results"]))
        self.fixtures = bound.tool_bindings
        self.compiler = graph_inputs.GraphLeafInputs(composition, self.prompt_limit, manifest["digest"])
        self.plan = kernel.RoundPlan(composition["instances"])
        self.frame = kernel.RoundFrame(inputs, bound.concurrency)
        self.deps = self.plan.leaf_dependencies()
        self.leaves: dict = {}
        self.tools: dict = {}
        self.remaining = graph_inputs.RESULT_LIMIT

    def reserve(self, ready):
        node, ports = ready[0]
        path = node["path"]
        if node["kind"] == "tool":
            fixture = self.fixtures[path]
            if canonical_sha256(ports["request"]) != fixture["request_sha256"]:
                raise ValueError(f"Replay inputs differ from the original tool request at {path}")
            return kernel.Reservation([kernel.Ticket(path, fixture)])
        if self.frame.active and self.budget.tokens < self.limits["max_leaf_tokens"]:
            # Settlement returns the unspent part of each active reservation to this budget.
            return kernel.Reservation()
        evidence = {dep: self.frame.completed[dep]["result"] for dep in self.deps[path] if dep in self.fixtures}
        task = {"task": ports["task"], "tool_results": evidence} if evidence else ports["task"]
        task_bytes = graph_inputs.bounded_json(task, self.prompt_limit)
        request, prompt = self.compiler.compile(path, task_bytes)
        payload = {"operation": "replay-leaf", "agent": node["ref"], "instance": path, "prompt": prompt.decode(),
                   "response_schema": graph_inputs.leaf_result_schema(node)}
        if "model_revision" in self.limits:
            payload["model_revision"] = self.limits["model_revision"]
        allowance = self.budget.reserve(self.limits["max_leaf_tokens"])
        return kernel.Reservation([kernel.Ticket(path, _LeafTicket(request, payload, allowance))])

    def dispatch(self, ticket, stop_requested):
        if ticket.path in self.fixtures:
            return ticket.payload["result"]
        leaf: _LeafTicket = ticket.payload
        if stop_requested():
            raise InterruptedError("Replay stopped before model dispatch")
        return leaf.allowance.invoke(self.send, leaf.payload)

    def settle(self, ticket, outcome):
        path = ticket.path
        if not outcome.sent:
            if path not in self.fixtures:
                self.budget.tokens += ticket.payload.allowance.tokens
            return kernel.NodeEffects()
        result = outcome.result()
        if path in self.fixtures:
            self.tools[path] = {"attempt": ticket.payload["attempt"], "result_sha256": canonical_sha256(result)}
        else:
            leaf: _LeafTicket = ticket.payload
            self.budget.tokens += leaf.allowance.tokens
            agents.validate_result(result, leaf.payload["response_schema"])
            self.leaves[path] = {
                "prompt_bytes": leaf.request["prompt_bytes"], "prompt_sha256": leaf.request["prompt_sha256"],
                "result": result, "tokens": self.limits["max_leaf_tokens"] - leaf.allowance.tokens,
                "result_sha256": canonical_sha256(result),
            }
            if "model_revision" in leaf.payload:
                self.leaves[path].update(prompt=leaf.payload["prompt"], model_revision=leaf.payload["model_revision"])
        self.remaining -= len(graph_inputs.bounded_json(result, self.remaining))
        return kernel.NodeEffects({path: {"result": result}})

    def control(self):
        if time.monotonic() >= self.budget.deadline:
            raise TimeoutError("The original workflow deadline expired")
        return kernel.RoundControl()
