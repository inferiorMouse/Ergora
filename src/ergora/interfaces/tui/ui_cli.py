"""CLI subcommands for Ergora's terminal cockpit, session inspection, doctor, and Obsidian theme."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

import ergora.configuration.projects as projects
from ergora import __version__
from ergora.agents import run_inspection
from ergora.agents.sessions import session_records
from ergora.execution.capabilities import execution_capability_matrix
from ergora.interfaces.presentation.brand import GLYPH_COMPACT_ASCII, brand_payload
from ergora.interfaces.tui.tui import TuiLaunchConfig, run_tui
from ergora.operations import tools
from ergora.stdio import emit_json
from ergora.storage.state import State, resolve_home

_OPTIONAL_EXTRAS: tuple[tuple[str, str], ...] = (
    ("prompt_toolkit", "prompt_toolkit"),
    ("rich", "rich"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("mcp", "mcp"),
)


def _emit_json(payload: Any, code: int = 0) -> int:
    emit_json(payload)
    return code


def _register_tui_and_shortcuts(commands: Any) -> None:
    tui = commands.add_parser("terminal", help="Open the terminal cockpit")
    tui.add_argument("--project", help="Project ID to bind to the terminal session")
    tui.add_argument("-p", "--prompt", help="Execute an initial slash command (or opt-in turn) on startup")
    tui.add_argument(
        "-c",
        "--continue",
        dest="continue_last",
        action="store_true",
        help="Attach to the most recently active native session for the project",
    )
    tui.add_argument(
        "-r",
        "--resume",
        "--native-session",
        dest="native_session",
        metavar="SESSION",
        help="Attach to an explicit recorded native session ID under the project",
    )
    tui.add_argument(
        "--supervisor-session",
        dest="supervisor_session",
        metavar="SUP_SESSION",
        help="Optional persistent Autopilot supervisor session ID to inspect/bind",
    )
    tui.add_argument(
        "--run",
        dest="run_id",
        metavar="RUN_ID",
        help="Optional Autopilot run ID to attach directly",
    )
    tui.add_argument(
        "--agent-role",
        dest="agent_role",
        help="Optional native agent role for starting a new native session when --enable-turns is set",
    )
    tui.add_argument(
        "--enable-turns",
        dest="enable_turns",
        action="store_true",
        help="Opt in to sending foreground native agent turns for plain prompts",
    )
    tui.add_argument(
        "--turn-timeout",
        dest="turn_timeout",
        type=int,
        default=300,
        help="Per-turn timeout in seconds for opt-in native agent turns (default: 300)",
    )
    tui.add_argument("--banner", action="store_true", help="Emit a single ANSI-free CI banner when non-interactive")
    tui.add_argument("--allow-shell", action="store_true", help="Allow !command local execution without shell expansion")

    resume = commands.add_parser("resume", help="List project native sessions or attach to one in the terminal cockpit")
    resume.add_argument("session_id", nargs="?", help="Optional native session ID to inspect or attach")
    resume.add_argument("--project", help="Project ID whose native sessions to inspect")
    resume.add_argument("--json", action="store_true", dest="as_json")


def _register_theme_parser(commands: Any) -> None:
    theme = commands.add_parser("theme", help="Brand palette and CI banners")
    theme_ops = theme.add_subparsers(dest="operation", required=True)

    show_op = theme_ops.add_parser("show", help="Show Obsidian Minimal palette and Convergent Prism brand metadata")
    show_op.add_argument("--json", action="store_true", dest="as_json")

    banner_op = theme_ops.add_parser("banner", help="Render one CI-safe plain-text character banner")
    banner_op.add_argument("--json", action="store_true", dest="as_json")


def register_doctor_parser(commands: Any) -> None:
    doctor = commands.add_parser("doctor", help="Check installation, workspace and project readiness")
    doctor.set_defaults(command="doctor")
    doctor.add_argument("--project", help="Inspect this project's effective tool bindings and recent runs")
    doctor.add_argument("--probe", action="store_true", help="With --project, probe versions, credentials and TCP without calling models")
    doctor.add_argument("--timeout", type=int, help="Total active probe budget in seconds (1–30, default 5)")
    doctor.add_argument("--json", action="store_true", dest="as_json", help="Include complete diagnostic receipts as JSON")


def register_ui_parsers(commands: Any) -> None:
    """Register terminal cockpit, resume, and theme subcommands."""
    _register_tui_and_shortcuts(commands)
    _register_theme_parser(commands)


def _require_non_blank_flag(value: str | None, flag: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{flag} requires a non-empty value")
    return cleaned


def _resolve_project(state: State, explicit: str | None) -> str | None:
    if explicit is not None:
        return _require_non_blank_flag(explicit, "--project")
    items = projects.list_projects(state)
    if len(items) == 1:
        return str(items[0].get("id") or "") or None
    return None


def _latest_native_session_id(state: State, project_id: str | None) -> str:
    """Resolve the most recently active native session under project_id without fabricated fallbacks."""
    if not project_id:
        raise ValueError("Cannot resolve --continue without a project; pass --project <id>")
    return session_records.latest_active_session_id(state, project_id)


def handle_tui(args: Any) -> int:
    explicit_project = _require_non_blank_flag(args.project, "--project")
    native_id = _require_non_blank_flag(args.native_session, "--native-session/--resume")
    supervisor_id = _require_non_blank_flag(args.supervisor_session, "--supervisor-session")
    run_id = _require_non_blank_flag(args.run_id, "--run")
    agent_role = _require_non_blank_flag(args.agent_role, "--agent-role")
    if native_id is not None and args.continue_last:
        raise ValueError("Pass either --continue or --resume/--native-session, not both")
    state = State(args.home)
    project_id = _resolve_project(state, explicit_project)
    if native_id is None and args.continue_last:
        native_id = _latest_native_session_id(state, project_id)
    return run_tui(
        state,
        TuiLaunchConfig(
            project=project_id,
            native_session=native_id,
            supervisor_session=supervisor_id,
            run_id=run_id,
            agent_role=agent_role,
            initial_prompt=args.prompt,
            banner=args.banner,
            allow_shell=args.allow_shell,
            allow_agent_turns=args.enable_turns,
            turn_timeout=args.turn_timeout,
        ),
    )


def launch_default_tui(home: Path | None = None) -> int:
    """Launch the default inline TUI when bare ``ergora`` is invoked in an interactive TTY."""
    state = State(home)
    return run_tui(state)


def handle_doctor(args: Any) -> int:
    if (args.probe or args.timeout is not None) and not args.project:
        raise ValueError("--probe and --timeout require --project")
    root = resolve_home(args.home)
    extras = {name: importlib.util.find_spec(mod) is not None for name, mod in _OPTIONAL_EXTRAS}
    if args.project is not None:
        state = State(args.home, read_only=True)
        registered = projects.list_projects(state)
        active = args.project
        checks = tools.doctor(state, args.project, probe=args.probe, timeout=5 if args.timeout is None else args.timeout)
        runs_count = run_inspection.recent_run_count(state, active)
    elif os.path.lexists(root / "ergora.sqlite3"):
        state = State(args.home, read_only=True)
        registered = projects.list_projects(state)
        active = registered[0]["id"] if len(registered) == 1 else None
        checks = {"execution_capabilities": execution_capability_matrix()}
        runs_count = run_inspection.recent_run_count(state, active) if active else 0
    else:
        registered = []
        active = None
        checks = {"execution_capabilities": execution_capability_matrix()}
        runs_count = 0
    payload = {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "state_directory": str(root),
        "projects_count": len(registered),
        "optional_extras": extras,
        "active_project": active,
        "projects": [{"id": p["id"], "repo": p["repo"]} for p in registered],
        "runs_count": runs_count,
        "theme": "obsidian",
        **checks,
    }
    if args.as_json:
        return _emit_json(payload)
    print(f"Ergora Doctor v{payload['version']} (Python {payload['python']} on {payload['platform']})")
    print(f"  State directory   : {payload['state_directory']}")
    print(f"  Projects          : {payload['projects_count']}")
    print(f"  Active project    : {active or '(none)'}")
    print(f"  Recent Agent runs : {payload['runs_count']}")
    print(f"  Theme             : {payload['theme']}")
    print("  Optional extras   : " + ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in extras.items()))
    print(f"  {'Operation':24} {'Requested':36} Effective")
    for operation, row in payload["execution_capabilities"].items():
        print(f"  {operation:24} {row['requested']:36} {row['effective']}")
    if args.project is not None:
        print(f"  Project revision  : {checks['project_revision']} ({checks['configuration_sha256']})")
        for check in checks["checks"]:
            print(f"  {check['layer']} ({check['tool']}): {check['task_availability']}, probe={check['probe_status']}")
            print(
                f"    installed={check['installed']} version={check['version']} "
                f"authentication={check['authentication']} connectivity={check['connectivity']}"
            )
            if check.get("error"):
                print(f"    error={check['error']}")
            for hint in check["remediation"]:
                print(f"    {hint}")
    return 0


def handle_resume(args: Any) -> int:
    explicit_project = _require_non_blank_flag(args.project, "--project")
    session_id = _require_non_blank_flag(args.session_id, "session_id")
    state = State(args.home)
    project_id = _resolve_project(state, explicit_project)
    if session_id is not None:
        if not project_id:
            raise ValueError("Pass --project <id> when inspecting or resuming a native session")
        detail = session_records.inspect_session(state, project_id, session_id, verify_executable=False)
        if not args.as_json and sys.stdin.isatty() and sys.stdout.isatty():
            return run_tui(state, TuiLaunchConfig(project=project_id, native_session=str(detail["id"])))
        payload = {
            "project": project_id,
            "selected_session": detail["id"],
            "session": detail,
        }
        if args.as_json:
            return _emit_json(payload)
        print(
            f"Native session: {detail['id']} (project={project_id}, role={detail['role']}, "
            f"status={detail['status']}, can_continue={detail['can_continue']})"
        )
        print(f"  Latest parent : {detail['latest_run']}")
        print(f"  Sandbox       : {detail['sandbox']}")
        if detail.get("reason"):
            print(f"  Reason        : {detail['reason']}")
        print(f"Attach interactively via `ergora ui terminal --project {project_id} --native-session {detail['id']}`.")
        return 0

    sessions_list: list[dict[str, Any]] = []
    if project_id:
        res = session_records.sessions(state, project_id, after=0, limit=20)
        if isinstance(res, dict):
            sessions_list = list(res.get("sessions", []))
    payload = {
        "project": project_id,
        "selected_session": None,
        "sessions": sessions_list,
    }
    if args.as_json:
        return _emit_json(payload)
    if not sessions_list:
        print(f"No recorded native sessions found (project={project_id or '(none)'}).")
        return 0
    print(f"Recent native sessions for {project_id}:")
    for item in sessions_list:
        print(
            f"  - {item.get('id', '?')} role={item.get('role', '?')} "
            f"status={item.get('status', '?')} can_continue={item.get('can_continue')}"
        )
    return 0


def _theme_show(args: Any) -> int:
    payload = brand_payload()
    if args.as_json:
        return _emit_json(payload)
    print(payload["glyphs"]["compact_ascii"])
    print(f"{payload['name']} v{payload['version']} — {payload['tagline']}")
    print(f"Theme: {payload['default_theme']} (canvas={payload['palette']['bg_canvas']}, accent={payload['palette']['accent_primary']})")
    return 0


def _theme_banner(args: Any) -> int:
    if args.as_json:
        return _emit_json({"banner": GLYPH_COMPACT_ASCII})
    print(GLYPH_COMPACT_ASCII)
    return 0


def handle_theme(args: Any) -> int:
    handlers = {
        "show": lambda: _theme_show(args),
        "banner": lambda: _theme_banner(args),
    }
    handler = handlers.get(args.operation)
    if handler is None:
        raise ValueError(f"Unsupported theme operation: {args.operation!r}")
    return handler()
