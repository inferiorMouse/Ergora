"""Give a detached local GPU Job its own long-lived guard owner on Linux."""

import os
import socket
import sqlite3
import sys
import time
from dataclasses import asdict
from pathlib import Path

from ergora.runtime.jobs import JobHandle
from ergora.storage.assets import canonical_json_bytes


def _own(directory: Path, attempt: str, deadline: float):
    from ergora.agents.tools import job_tool
    from ergora.autopilot.attempts import tool_nodes
    from ergora.autopilot.state import _records, _store, external_ops

    state = _records.database(directory, write=True)
    read_state = _records.database(directory)
    run = _records.projection(state, directory.name)
    op = external_ops.operation_for_attempt(state, directory.name, attempt)
    if not op or op["state"] != external_ops.WAITING or op["fencing_epoch"] != run["fencing_epoch"]:
        raise ValueError("Missing or stale GPU operation")
    entry, = [e for e in _store.active_in_flight_list(run) if e["agent_run_id"] == attempt]
    record = tool_nodes.original(entry["input_dir"], op["request_digest"])
    intent = record["binding"]["intent"]
    if (entry["input_digest"] != op["request_digest"] or record["operation_id"] != attempt
            or record["run_id"] != directory.name or not intent.get("gpu_pool_selection")
            or not tool_nodes.detached(run, entry["node"])):
        raise ValueError("Detached GPU Job differs from the reserved request")
    identity = tool_nodes.dispatch_identity(record)

    def _should_stop() -> bool:
        current = external_ops.operation_for_attempt(read_state, directory.name, attempt)
        return (not current or current["op_id"] != op["op_id"]
                or current["state"] not in (external_ops.WAITING, external_ops.RUNNING)
                or _store.stop_flag_present(directory))

    if _should_stop():
        return {"status": "not_dispatched"}
    stopped = _store.make_throttled_poll(_should_stop)

    deadline = min(deadline, entry["window_deadline"])
    return job_tool.run(state, identity, deadline - time.monotonic(), stopped, deadline=deadline,
                        operation_key=op["operation_key"])


if __name__ == "__main__":
    _, root, operation, expires, channel, lock = sys.argv
    with socket.socket(fileno=int(channel)) as connection:
        try:
            response = _own(Path(root), operation, float(expires))
            document = asdict(response) if isinstance(response, JobHandle) else response
        except (OSError, ValueError, RuntimeError, sqlite3.OperationalError) as error:
            document = {"error": str(error)[:512]}
        finally:
            # Inherit the driver lock through native submission even if the CLI is killed.
            # Release it before waiting for the long-lived guard thread on interpreter exit.
            os.close(int(lock))
        connection.sendall(canonical_json_bytes(document))
