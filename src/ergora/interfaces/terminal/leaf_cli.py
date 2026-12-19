"""Shared admission and execution options for standalone Agent inputs."""

from pathlib import Path

from ergora.agents import runs
from ergora.agents.attempts import invocation, run_admission
from ergora.storage.state import State


def add_options(operation, *, execute: bool) -> None:
    operation.add_argument("--mode", choices=("text-only", "task-mcp"))
    operation.add_argument("--backend", choices=sorted({tool for choices in invocation.CHOICES.values() for tool in choices}),
                           help="Registered Agent backend; unsupported role/mode/configuration fails admission")
    operation.add_argument("--model")
    operation.add_argument("--effort", help="Reasoning effort level mapped to the backend's native effort field")
    operation.add_argument("--use-project-bindings", action="store_true",
                           help="Resolve the leaf backend/model from the project's bound role configuration")
    operation.add_argument("--allow-provider-switch", action="store_true",
                           help="Explicitly authorize switching away from an agent's invocation_minimum backend/model (requires --backend-reason)")
    operation.add_argument("--backend-reason")
    operation.add_argument(
        "--codex-config",
        type=Path,
        help=(
            "Inference settings only (required for a custom model_provider because restricted Codex calls "
            "pass --ignore-user-config); native tool and permission settings are ignored"
        ),
    )
    if execute:
        operation.add_argument("--timeout", type=int, help="Maximum backend runtime in seconds")
        operation.add_argument("--inactivity-timeout", type=int, help=(
            "Seconds without backend output "
            f"(default: {run_admission.DEFAULT_LEAF_INACTIVITY_TIMEOUT} when neither limit is set)"))


def run_input(args) -> dict:
    return runs.run_input(
        State(args.home), args.project, args.directory, args.timeout,
        inactivity_timeout=args.inactivity_timeout,
        backend=args.backend, model=args.model, effort=args.effort, reason=args.backend_reason,
        codex_config=args.codex_config, mode=args.mode, input_digest=args.input_digest,
        use_project_bindings=args.use_project_bindings,
        allow_provider_switch=args.allow_provider_switch)
