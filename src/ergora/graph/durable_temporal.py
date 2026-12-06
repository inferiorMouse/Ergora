"""Optional Temporal wait at a committed graph round boundary."""

import math
from collections.abc import Callable
from contextlib import suppress

from ergora.graph.loop import LoopNode


async def wait_for_next_round(loop: LoopNode, checkpoint: dict, *, wake_at: float, stopped: Callable[[], bool],
                              continue_as_new: bool = False) -> str:
    """Wait on the original deadline inside a Temporal workflow, preserving its checkpoint on rollover."""
    try:
        from temporalio import workflow
    except ImportError as error:
        raise RuntimeError("Durable graph waits require the temporalio SDK (1.34.0)") from error

    info = workflow.info()
    if (checkpoint["workflow_id"] != info.workflow_id
            or checkpoint["first_run_id"] != info.first_execution_run_id
            or checkpoint["max_rounds"] != loop.max_rounds):
        raise ValueError("Durable graph boundary differs from the original workflow or round budget")
    if type(checkpoint["round"]) is not int or not 1 <= checkpoint["round"] <= loop.max_rounds:
        raise ValueError("Invalid committed round")
    if info.continued_run_id != checkpoint.get("previous_run_id"):
        raise ValueError("Durable graph checkpoint differs from its predecessor")
    if stopped():
        return "stopped"
    if checkpoint["round"] == loop.max_rounds:
        return "max_rounds"
    deadline = checkpoint["deadline"]
    if not all(isinstance(value, float | int) and not isinstance(value, bool) and math.isfinite(value)
               for value in (wake_at, deadline)):
        raise ValueError("Durable graph waits require finite clock values")
    delay = min(wake_at, deadline) - workflow.time()
    if delay > 0 and not stopped():
        with suppress(TimeoutError):
            await workflow.wait_condition(stopped, timeout=delay)
    await workflow.wait_condition(workflow.all_handlers_finished)
    if stopped():
        return "stopped"
    if workflow.time() >= deadline:
        return "expired"
    if continue_as_new:
        workflow.continue_as_new({**checkpoint, "round": checkpoint["round"] + 1, "previous_run_id": info.run_id})
    return "continue"
