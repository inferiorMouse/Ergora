"""Verify completed leaves against the original Agent run or tool operation."""

from ergora.autopilot import _agent_receipts, tool_nodes
from ergora.autopilot._agent_receipts import ReceiptVerificationError, VerifiedLeafReceipt
from ergora.evidence import agent_sources
from ergora.storage.state import State


def verify_leaf(state: State, run: dict, leaf: dict, *, require_policy: bool = False) -> VerifiedLeafReceipt:
    if "capability" not in leaf:
        return _agent_receipts.verify_agent_leaf(state, run, leaf, require_policy=require_policy)
    path = leaf["path"]
    node = _agent_receipts.completed_node(run, path)
    run_id = node["last_run_id"]
    try:
        record, result = tool_nodes.inspect(state, run, leaf, node["tool_attempt"])
        document = tool_nodes.document(record, result)
        digest = agent_sources.sha(document)
        if node["tool_attempt"]["agent_run_id"] != run_id or node["tool_attempt"]["input_digest"] != node["last_input_digest"] or digest != node["output_sha256"]:
            raise ValueError("Tool receipt differs from its original attempt")
    except (KeyError, ValueError, OSError) as error:
        raise ReceiptVerificationError(path, str(error)) from error
    receipt = {"node": path, "short_node": leaf["short_path"], "role": "tool", "agent_run_id": run_id,
               "input_digest": node["last_input_digest"], "result_sha256": digest, "verdict": None,
               "summary": document["summary"], "verified": True, "capability": leaf["capability"]}
    return VerifiedLeafReceipt(receipt, document, {"request": {"task_sha256": node["last_input_digest"]},
                               "leaf_envelope": {"upstream": record["upstream"]}}, b"", record["round"])
