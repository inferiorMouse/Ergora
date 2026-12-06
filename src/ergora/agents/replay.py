"""Execute a frozen workflow case against a metered model and original tool fixtures."""

import time

from ergora.agents import graphs
from ergora.definitions import agents, workflows
from ergora.graph import kernel
from ergora.storage.assets import canonical_sha256


def run_case(manifest, case, directory, budget, limits, *, send) -> dict:
    composition = manifest["composition"]
    limit = limits["max_prompt_bytes"]
    inputs = case["ports"] if "ports" in case else {"task": case["task"]}
    bound = graphs.bind_round_options(composition, inputs, graphs.RoundOptions(
        "replay", limit, max_concurrency=limits["max_concurrency"], fixtures=limits["tool_results"]))
    compiler = graphs.GraphLeafInputs(composition, limit, workflows.RENDER_POLICY_V3, manifest["digest"])
    plan = kernel.RoundPlan(composition["instances"])
    frame = kernel.RoundFrame(inputs, bound.concurrency)
    deps = plan.leaf_dependencies()
    directory.mkdir()
    leaves, tools = {}, {}
    remaining = graphs.RESULT_LIMIT

    def reserve(ready):
        node, ports = ready[0]
        path = node["path"]
        if node["kind"] == "tool":
            fixture = bound.tool_bindings[path]
            if canonical_sha256(ports["request"]) != fixture["request_sha256"]:
                raise ValueError(f"Replay inputs differ from the original tool request at {path}")
            return kernel.Reservation([kernel.Ticket(path, fixture)])
        if frame.active and budget.tokens < limits["max_leaf_tokens"]:
            # Settlement returns the unspent part of each active reservation to this budget.
            return kernel.Reservation()
        evidence = {dep: frame.completed[dep]["result"] for dep in deps[path] if dep in bound.tool_bindings}
        task = {"task": ports["task"], "tool_results": evidence} if evidence else ports["task"]
        task_bytes = graphs.bounded_json(task, limit)
        request, prompt = compiler.compile(path, task_bytes)
        payload = {"operation": "replay-leaf", "agent": node["ref"], "instance": path, "prompt": prompt.decode(),
                   "response_schema": graphs.leaf_result_schema(node)}
        if "model_revision" in limits:
            payload["model_revision"] = limits["model_revision"]
        allowance = budget.reserve(limits["max_leaf_tokens"])
        return kernel.Reservation([kernel.Ticket(path, (request, payload, allowance))])

    def dispatch(ticket, stop_requested):
        if ticket.path in bound.tool_bindings:
            return ticket.payload["result"]
        _, payload, allowance = ticket.payload
        if stop_requested():
            raise InterruptedError("Replay stopped before model dispatch")
        return allowance.invoke(send, payload)

    def settle(ticket, outcome):
        nonlocal remaining
        path = ticket.path
        if not outcome.sent:
            if path not in bound.tool_bindings:
                budget.tokens += ticket.payload[2].tokens
            return kernel.NodeEffects()
        result = outcome.result()
        if path in bound.tool_bindings:
            tools[path] = {"attempt": ticket.payload["attempt"], "result_sha256": canonical_sha256(result)}
        else:
            request, payload, allowance = ticket.payload
            budget.tokens += allowance.tokens
            agents.validate_result(result, payload["response_schema"])
            leaves[path] = {"prompt_bytes": request["prompt_bytes"], "prompt_sha256": request["prompt_sha256"],
                            "result": result, "tokens": limits["max_leaf_tokens"] - allowance.tokens,
                            "result_sha256": canonical_sha256(result)}
            if "model_revision" in payload:
                leaves[path].update(prompt=payload["prompt"], model_revision=payload["model_revision"])
        remaining -= len(graphs.bounded_json(result, remaining))
        return kernel.NodeEffects({path: {"result": result}})

    def control():
        if time.monotonic() >= budget.deadline:
            raise TimeoutError("The original workflow deadline expired")
        return kernel.RoundControl()

    result = kernel.run_round(plan, frame, reserve=reserve, dispatch=dispatch, settle=settle, control=control)
    if result.status != "complete":
        raise ValueError("Replay did not reach the complete workflow outputs")
    graphs.bounded_json(result.outputs, graphs.RESULT_LIMIT)
    return {"status": "completed", "outputs": result.outputs, "leaves": leaves, **({"tools": tools} if tools else {})}
