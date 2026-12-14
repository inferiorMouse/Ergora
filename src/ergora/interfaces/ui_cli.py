"""CLI subcommands for Ergora's inline TUI, Obsidian theme/animations, local pets, and ergonomic shortcuts."""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path
from typing import Any

import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
from ergora import __version__
from ergora.execution.capabilities import execution_capability_matrix
from ergora.interfaces.animation_importer import (
    DEFAULT_CODEX_PET_BASE_URL,
    DEFAULT_CODEX_PET_LICENSE,
    DEFAULT_CODEX_PET_REPO,
    GifImportOptions,
    PetInstallOptions,
    curated_pet_catalog,
    import_codex_pet_directory,
    import_gif,
    install_codex_pet,
)
from ergora.interfaces.animations import (
    VALID_MODES,
    VALID_SCENES,
    animations_payload,
    load_local_packs,
    render_frame,
    select_animation,
)
from ergora.interfaces.brand import brand_payload
from ergora.interfaces.keybindings import (
    format_cheat_sheet,
    keybindings_path,
    keybindings_payload,
    reset_keybindings,
    save_keybindings,
)
from ergora.interfaces.tui import MODE_ORDER, TuiLaunchConfig, run_tui
from ergora.storage.state import State

_OPTIONAL_EXTRAS: tuple[tuple[str, str], ...] = (
    ("prompt_toolkit", "prompt_toolkit"),
    ("rich", "rich"),
    ("Pillow", "PIL"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("temporalio", "temporalio"),
    ("mcp", "mcp"),
)


def _emit_json(payload: Any, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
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
    tui.add_argument("--animation-mode", choices=sorted(VALID_MODES), default="default")
    tui.add_argument("--banner", action="store_true", help="Emit a single ANSI-free CI banner when non-interactive")
    tui.add_argument("--allow-shell", action="store_true", help="Allow !command local execution without shell expansion")

    status = commands.add_parser("status", help="Show Ergora workspace, projects, and UI readiness overview")
    status.add_argument("--project", help="Focus on one project ID")
    status.add_argument("--json", action="store_true", dest="as_json")

    resume = commands.add_parser("resume", help="List recent sessions or resume one in the inline TUI")
    resume.add_argument("session_id", nargs="?", help="Optional session ID to resume")
    resume.add_argument("--project", help="Project ID whose sessions to inspect")
    resume.add_argument("--json", action="store_true", dest="as_json")

    keymap = commands.add_parser("keymap", help="Inspect, customize, or reset TUI keybindings")
    keymap.add_argument("--set", dest="set_binding", metavar="ACTION=KEYS", help="Override one keybinding")
    keymap.add_argument("--reset", action="store_true", help="Reset custom keybindings to defaults")
    keymap.add_argument("--json", action="store_true", dest="as_json")


def _register_theme_parser(commands: Any) -> None:
    theme = commands.add_parser("theme", help="Brand palette, character animations, CI banners, and keybindings")
    theme_ops = theme.add_subparsers(dest="operation", required=True)

    show_op = theme_ops.add_parser("show", help="Show Obsidian Minimal palette and Convergent Prism brand metadata")
    show_op.add_argument("--json", action="store_true", dest="as_json")

    anims_op = theme_ops.add_parser("animations", help="List built-in and local character animations")
    anims_op.add_argument("--scene", choices=sorted(VALID_SCENES))
    anims_op.add_argument("--json", action="store_true", dest="as_json")

    banner_op = theme_ops.add_parser("banner", help="Render one CI-safe plain-text character banner")
    banner_op.add_argument("--scene", choices=sorted(VALID_SCENES), default="startup")
    banner_op.add_argument("--mode", choices=sorted(VALID_MODES), default="default")
    banner_op.add_argument("--rate", type=float, help="Override easter-egg probability in [0.0, 1.0]")
    banner_op.add_argument("--seed", type=int, help="Deterministic seed for reproducible CI banners")
    banner_op.add_argument("--color", action="store_true", help="Use ANSI color frames instead of plain CI ASCII")
    banner_op.add_argument("--json", action="store_true", dest="as_json")

    imp_op = theme_ops.add_parser("import-gif", help="Convert a local GIF/WebP/PNG into a dual-tier character pack")
    imp_op.add_argument("source", type=Path, help="Path to local .gif, .webp, or .png file")
    imp_op.add_argument("--scene", choices=sorted(VALID_SCENES), default="startup")
    imp_op.add_argument("--id", dest="anim_id", help="Custom animation pack ID")
    imp_op.add_argument("--title", help="Display title")
    imp_op.add_argument("--cols", type=int, default=24, help="Character width (8..48)")
    imp_op.add_argument("--max-frames", type=int, default=8, help="Maximum sampled frames (1..24)")
    imp_op.add_argument("--fps", type=float, help="Override frames per second")
    imp_op.add_argument("--author", help="Creator attribution")
    imp_op.add_argument("--license", dest="license_name", help="Asset license note")
    imp_op.add_argument("--source-url", help="Origin URL for attribution")

    keymap_op = theme_ops.add_parser("keymap", help="Inspect, customize, or reset TUI keybindings")
    keymap_op.add_argument("--set", dest="set_binding", metavar="ACTION=KEYS", help="Override one keybinding")
    keymap_op.add_argument("--reset", action="store_true", help="Reset custom keybindings to defaults")
    keymap_op.add_argument("--json", action="store_true", dest="as_json")


def _register_pet_parser(commands: Any) -> None:
    pet = commands.add_parser("pet", help="Browse and install character packs")
    pet_ops = pet.add_subparsers(dest="operation", required=True)

    cat_op = pet_ops.add_parser("catalog", help="List available character packs")
    cat_op.add_argument("--theme", help="Filter by theme (ai-mascot, minimal-tech, classic-pet, meme-pet)")
    cat_op.add_argument("--json", action="store_true", dest="as_json")

    list_op = pet_ops.add_parser("list", help="List locally installed character packs under <ergora_home>")
    list_op.add_argument("--json", action="store_true", dest="as_json")

    inst_op = pet_ops.add_parser("install", help="Install a character pack")
    inst_op.add_argument("target", help="Catalog ID or directory with --from-dir")
    inst_op.add_argument("--from-dir", action="store_true", help="Import from a local pet.json + spritesheet directory")
    inst_op.add_argument("--slug", help="Override pet slug when using --from-dir")
    inst_op.add_argument("--cols", type=int, default=24, help="Character width (8..48)")
    inst_op.add_argument("--base-url", default=DEFAULT_CODEX_PET_BASE_URL)
    inst_op.add_argument("--timeout", type=int, default=20)

    prev_op = pet_ops.add_parser("preview", help="Preview one character animation by ID or random selection")
    prev_op.add_argument("--id", dest="anim_id", help="Specific animation ID to render")
    prev_op.add_argument("--scene", choices=sorted(VALID_SCENES), default="startup")
    prev_op.add_argument("--color", action="store_true", help="Render ANSI color frame")
    prev_op.add_argument("--json", action="store_true", dest="as_json")


def register_doctor_parser(commands: Any) -> None:
    doctor = commands.add_parser("doctor", help="Check installation readiness")
    doctor.set_defaults(command="doctor")
    doctor.add_argument("--json", action="store_true", dest="as_json")


def register_ui_parsers(commands: Any) -> None:
    """Register ergonomic CLI/TUI, theme, pet, doctor, status, resume, and keymap subcommands."""
    _register_tui_and_shortcuts(commands)
    _register_theme_parser(commands)
    _register_pet_parser(commands)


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
        payload = agent_runs.sessions(state, project_id, after=0, limit=1)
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
            animation_mode=args.animation_mode,
            banner=args.banner,
            allow_shell=args.allow_shell,
        ),
    )


def launch_default_tui(home: Path | None = None) -> int:
    """Launch the default inline TUI when bare ``ergora`` is invoked in an interactive TTY."""
    state = State(home)
    return run_tui(state)


def handle_doctor(args: Any) -> int:
    state = State(args.home)
    extras = {name: importlib.util.find_spec(mod) is not None for name, mod in _OPTIONAL_EXTRAS}
    registered = projects.list_projects(state)
    packs = load_local_packs(state.root)
    payload = {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "state_directory": str(state.root),
        "projects_count": len(registered),
        "local_animation_packs": len(packs),
        "keybindings_path": str(keybindings_path(state.root)),
        "optional_extras": extras,
        "execution_capabilities": execution_capability_matrix(),
    }
    if args.as_json:
        return _emit_json(payload)
    print(f"Ergora Doctor v{payload['version']} (Python {payload['python']} on {payload['platform']})")
    print(f"  State directory   : {payload['state_directory']}")
    print(f"  Projects          : {payload['projects_count']}")
    print(f"  Local anim packs  : {payload['local_animation_packs']}")
    print(f"  Keybindings       : {payload['keybindings_path']}")
    print("  Optional extras   : " + ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in extras.items()))
    print(f"  {'Operation':24} {'Requested':36} Effective")
    for operation, row in payload["execution_capabilities"].items():
        print(f"  {operation:24} {row['requested']:36} {row['effective']}")
    return 0


def handle_status(args: Any) -> int:
    state = State(args.home)
    registered = projects.list_projects(state)
    active = _resolve_project(state, args.project)
    runs: list[dict[str, Any]] = []
    if active:
        try:
            runs = agent_runs.runs(state, active)
        except Exception:
            runs = []
    payload = {
        "version": __version__,
        "state_directory": str(state.root),
        "active_project": active,
        "projects": [{"id": p.get("id"), "repo": p.get("repo")} for p in registered],
        "runs_count": len(runs),
        "local_animation_packs": len(load_local_packs(state.root)),
        "theme": "obsidian",
    }
    if args.as_json:
        return _emit_json(payload)
    print(f"Ergora v{payload['version']} | state={payload['state_directory']} | theme=obsidian")
    print(f"  Active project    : {active or '(none)'}")
    print(f"  Projects          : {len(registered)}")
    print(f"  Recorded runs     : {len(runs)}")
    print(f"  Local anim packs  : {payload['local_animation_packs']}")
    return 0


def handle_resume(args: Any) -> int:
    state = State(args.home)
    project_id = _resolve_project(state, args.project)
    sessions_list: list[dict[str, Any]] = []
    if project_id:
        try:
            res = agent_runs.sessions(state, project_id, after=0, limit=20)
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


def handle_keymap(args: Any) -> int:
    state = State(args.home)
    return _theme_keymap(state, args)


def _theme_show(args: Any) -> int:
    payload = brand_payload()
    if args.as_json:
        return _emit_json(payload)
    print(payload["glyphs"]["compact_ascii"])
    print(f"{payload['name']} v{payload['version']} — {payload['tagline']}")
    print(f"Theme: {payload['default_theme']} (canvas={payload['palette']['bg_canvas']}, accent={payload['palette']['accent_primary']})")
    return 0


def _theme_animations(state: State, args: Any) -> int:
    payload = animations_payload(state.root, scene=args.scene)
    if args.as_json:
        return _emit_json(payload)
    print(
        f"Ergora Character Animations: total={payload['counts']['total']} "
        f"(geometry={payload['counts']['geometry']}, easter_egg={payload['counts']['easter_egg']})"
    )
    for item in payload["animations"]:
        print(f"  [{item['category']:<10}] {item['scene']:<9} {item['id']:<28} {item['title']}")
    return 0


def _theme_banner(state: State, args: Any) -> int:
    rng = random.Random(args.seed) if args.seed is not None else random.Random()
    selected = select_animation(
        args.scene,
        home=state.root,
        mode=args.mode,
        rate=args.rate,
        rng=rng,
    )
    if args.as_json:
        return _emit_json({"scene": args.scene, "mode": args.mode, "animation": selected})
    if selected is None:
        return 0
    if args.color and sys.stdout.isatty():
        print(render_frame(selected, -1, color=True))
    else:
        print(selected["reduced_motion_frame"])
    return 0


def _theme_import_gif(state: State, args: Any) -> int:
    result = import_gif(
        args.source,
        state.root,
        GifImportOptions(
            scene=args.scene,
            anim_id=args.anim_id,
            title=args.title,
            cols=args.cols,
            max_frames=args.max_frames,
            fps=args.fps,
            author=args.author,
            license_name=args.license_name,
            source_url=args.source_url,
        ),
    )
    return _emit_json(result)


def _theme_keymap(state: State, args: Any) -> int:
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
    state = State(args.home)
    handlers = {
        "show": lambda: _theme_show(args),
        "animations": lambda: _theme_animations(state, args),
        "banner": lambda: _theme_banner(state, args),
        "import-gif": lambda: _theme_import_gif(state, args),
        "keymap": lambda: _theme_keymap(state, args),
    }
    handler = handlers.get(args.operation)
    if handler is None:
        raise ValueError(f"Unsupported theme operation: {args.operation!r}")
    return handler()


def _pet_catalog(args: Any) -> int:
    pets = curated_pet_catalog()
    if args.theme:
        pets = [pet for pet in pets if pet["theme"] == args.theme]
    payload = {
        "repository": DEFAULT_CODEX_PET_REPO,
        "license": DEFAULT_CODEX_PET_LICENSE,
        "count": len(pets),
        "pets": pets,
    }
    if args.as_json:
        return _emit_json(payload)
    print(f"Curated {DEFAULT_CODEX_PET_REPO} ({len(pets)} verified v2 pets; {DEFAULT_CODEX_PET_LICENSE}):")
    for pet in pets:
        print(f"  {pet['slug']:<34} [{pet['theme']:<12}] {pet['name']} (@{pet['author']})")
    return 0


def _pet_list(state: State, args: Any) -> int:
    packs = load_local_packs(state.root)
    if args.as_json:
        return _emit_json({"count": len(packs), "packs": packs})
    if not packs:
        print("No locally installed animation/pet packs found.")
        return 0
    for pack in packs:
        print(f"  {pack['id']:<34} [{pack['scene']:<9}] {pack['title']}")
    return 0


def _pet_install(state: State, args: Any) -> int:
    if args.from_dir:
        opts = PetInstallOptions(cols=args.cols, slug=args.slug)
        result = import_codex_pet_directory(Path(args.target), state.root, opts)
    else:
        opts = PetInstallOptions(base_url=args.base_url, cols=args.cols, timeout=args.timeout)
        result = install_codex_pet(args.target, state.root, opts)
    return _emit_json(result)


def _pet_preview(state: State, args: Any) -> int:
    payload = animations_payload(state.root)
    if args.anim_id:
        chosen = next((item for item in payload["animations"] if item["id"] == args.anim_id), None)
        if chosen is None:
            raise ValueError(f"Animation ID not found: {args.anim_id!r}")
    else:
        chosen = select_animation(args.scene, home=state.root, mode="fun")
    if args.as_json:
        return _emit_json({"animation": chosen})
    if chosen is None:
        return 0
    print(render_frame(chosen, -1, color=args.color and sys.stdout.isatty()))
    return 0


def handle_pet(args: Any) -> int:
    state = State(args.home)
    handlers = {
        "catalog": lambda: _pet_catalog(args),
        "list": lambda: _pet_list(state, args),
        "install": lambda: _pet_install(state, args),
        "preview": lambda: _pet_preview(state, args),
    }
    handler = handlers.get(args.operation)
    if handler is None:
        raise ValueError(f"Unsupported pet operation: {args.operation!r}")
    return handler()
