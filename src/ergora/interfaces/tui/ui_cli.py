"""CLI subcommands for Ergora's inline TUI, Obsidian theme, and ergonomic shortcuts."""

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
from ergora.interfaces.presentation.keybindings import (
    format_cheat_sheet,
    keybindings_path,
    keybindings_payload,
    reset_keybindings,
    save_keybindings,
)
from ergora.interfaces.tui.tui import MODE_ORDER, TuiLaunchConfig, run_tui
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
    tui = commands.add_parser("terminal", help="Open the terminal console")
    tui.add_argument("--project", help="Project ID to bind to the TUI session")
    tui.add_argument("-p", "--prompt", help="Send an initial prompt or slash command on startup")
    tui.add_argument("-c", "--continue", dest="continue_last", action="store_true", help="Continue latest project session")
    tui.add_argument("-r", "--resume", dest="resume_session", metavar="SESSION", help="Bind TUI to a recorded session ID")
    tui.add_argument("--mode", choices=MODE_ORDER, default="guided", help="Initial execution mode")
    tui.add_argument("--model", help="Preferred model label for this interactive session")
    tui.add_argument("--goal", help="Draft a Goal Lock contract for the Supervisor on startup")
    tui.add_argument("--yes", action="store_true", help="Confirm --goal immediately without interactive prompt")
    tui.add_argument("--banner", action="store_true", help="Emit a single ANSI-free CI banner when non-interactive")
    tui.add_argument("--allow-shell", action="store_true", help="Allow !command local execution without shell expansion")

    resume = commands.add_parser("resume", help="List recent sessions or resume one in the inline TUI")
    resume.add_argument("session_id", nargs="?", help="Optional session ID to resume")
    resume.add_argument("--project", help="Project ID whose sessions to inspect")
    resume.add_argument("--json", action="store_true", dest="as_json")

    keymap = commands.add_parser("keymap", help="Inspect, customize, or reset TUI keybindings")
    keymap.add_argument("--set", dest="set_binding", metavar="ACTION=KEYS", help="Override one keybinding")
    keymap.add_argument("--reset", action="store_true", help="Reset custom keybindings to defaults")
    keymap.add_argument("--json", action="store_true", dest="as_json")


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
    """Register ergonomic CLI/TUI, theme, resume, and keymap subcommands."""
    _register_tui_and_shortcuts(commands)
    _register_theme_parser(commands)


def _resolve_project(state: State, explicit: str | None) -> str | None:
    if explicit:
        return explicit
    items = projects.list_projects(state)
    if len(items) == 1:
        return str(items[0].get("id") or "") or None
    return None


def _latest_session_id(state: State, project_id: str | None) -> str | None:
    if not project_id:
        return None
    try:
        payload = session_records.sessions(state, project_id, after=0, limit=1)
    except Exception:
        return None
    items = payload.get("sessions", []) if isinstance(payload, dict) else []
    if items:
        return str(items[0].get("id") or "") or None
    return None


def handle_tui(args: Any) -> int:
    state = State(args.home)
    project_id = _resolve_project(state, args.project)
    resume_id = args.resume_session
    if not resume_id and args.continue_last:
        resume_id = _latest_session_id(state, project_id) or "latest"
    return run_tui(
        state,
        TuiLaunchConfig(
            project=project_id,
            initial_mode=args.mode,
            model=args.model,
            resume_session=resume_id,
            initial_prompt=args.prompt,
            goal=args.goal,
            auto_confirm=args.yes,
            banner=args.banner,
            allow_shell=args.allow_shell,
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
        "keybindings_path": str(keybindings_path(root)),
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
    print(f"  Keybindings       : {payload['keybindings_path']}")
    print("  Optional extras   : " + ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in extras.items()))
    print(f"  {'Operation':24} {'Requested':36} Effective")
    for operation, row in payload["execution_capabilities"].items():
        print(f"  {operation:24} {row['requested']:36} {row['effective']}")
    if args.project is not None:
        print(f"  Project revision  : {checks['project_revision']} ({checks['configuration_sha256']})")
        for check in checks["checks"]:
            print(f"  {check['layer']} ({check['tool']}): {check['task_availability']}, probe={check['probe_status']}")
            print(f"    installed={check['installed']} version={check['version']} "
                  f"authentication={check['authentication']} connectivity={check['connectivity']}")
            if check.get("error"):
                print(f"    error={check['error']}")
            for hint in check["remediation"]:
                print(f"    {hint}")
    return 0


def handle_resume(args: Any) -> int:
    state = State(args.home)
    project_id = _resolve_project(state, args.project)
    sessions_list: list[dict[str, Any]] = []
    if project_id:
        try:
            res = session_records.sessions(state, project_id, after=0, limit=20)
            if isinstance(res, dict):
                sessions_list = list(res.get("sessions", []))
        except Exception:
            sessions_list = []
    if args.session_id and not args.as_json and sys.stdin.isatty() and sys.stdout.isatty():
        return run_tui(state, TuiLaunchConfig(project=project_id, resume_session=args.session_id))
    payload = {
        "project": project_id,
        "selected_session": args.session_id,
        "sessions": sessions_list,
    }
    if args.as_json:
        return _emit_json(payload)
    if args.session_id:
        print(f"Session target: {args.session_id} (project={project_id or '(none)'})")
        print(f"Launch interactively via `ergora ui terminal --resume {args.session_id}`.")
        return 0
    if not sessions_list:
        print(f"No recorded sessions found (project={project_id or '(none)'}).")
        return 0
    print(f"Recent sessions for {project_id}:")
    for item in sessions_list:
        print(f"  - {item.get('id', '?')} ({item.get('status', '?')})")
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


def handle_keymap(args: Any) -> int:
    state = State(args.home)
    if args.reset:
        removed = reset_keybindings(state.root)
        return _emit_json({"reset": True, "removed": removed, "bindings": keybindings_payload(state.root)["bindings"]})
    if args.set_binding:
        if "=" not in args.set_binding:
            raise ValueError("Expected ACTION=KEYS for --set")
        action, chord = args.set_binding.split("=", 1)
        existing = {
            item["action"]: item["keys"]
            for item in keybindings_payload(state.root)["bindings"]
            if item.get("source") == "user"
        }
        existing[action.strip()] = chord.strip()
        path = save_keybindings(state.root, existing)
        return _emit_json({"saved": str(path), "bindings": keybindings_payload(state.root)["bindings"]})
    payload = keybindings_payload(state.root)
    if args.as_json:
        return _emit_json(payload)
    print(format_cheat_sheet(state.root))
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
