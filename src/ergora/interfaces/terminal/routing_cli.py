"""Project role selection for validated bundled workflows and formal templates."""

from pathlib import Path

from ergora.agents.backend_adapters import registry as agent_backends
from ergora.configuration import role_contracts, routing
from ergora.definitions import workflows


def add_filter(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--template", choices=role_contracts.TEMPLATES, help="Limit roles to a formal template")
    group.add_argument("--preset", help="Limit roles to a bundled workflow preset")


def add_binding_options(bind_roles):
    add_filter(bind_roles)
    bind_roles.add_argument("--bindings-file", type=Path, help="JSON object mapping agent role names to binding objects")
    bind_roles.add_argument("--dry-run", action="store_true", help="Preview diff and preview_sha256 without modifying project state")


def role_matrix(state, args):
    matrix = routing.role_matrix(state, args.id, template=args.template, allowed_roles=workflows.preset_roles(args.preset))
    if args.preset is not None:
        matrix["preset"] = args.preset
    agent_backends.enrich_model_catalog(matrix["model_catalog"])
    return matrix


def bind_roles(state, args, read_json):
    if args.dry_run and args.preview_sha256 is not None:
        raise ValueError("--preview-sha256 cannot be combined with --dry-run")
    explicit_bindings: dict[str, dict] = {}
    if args.bindings_file is not None:
        loaded = read_json(args.bindings_file)
        if not isinstance(loaded, dict):
            raise ValueError("--bindings-file must contain a JSON object mapping agent roles to bindings")
        explicit_bindings.update(loaded)
    for spec in args.role_specs:
        role, binding = routing.parse_role_spec(spec)
        explicit_bindings[role] = binding
    tool_models = dict(routing.parse_tool_kv(item, label="tool-model") for item in args.tool_models) or None
    tool_efforts = dict(routing.parse_tool_kv(item, label="tool-effort") for item in args.tool_efforts) or None
    preview = routing.preview_role_bindings(state, args.id, routing.RoleSwitchRequest(
        expected_revision=args.revision, template=args.template, bindings=explicit_bindings or None,
        allowed_roles=workflows.preset_roles(args.preset),
        tool_models=tool_models, tool_efforts=tool_efforts,
    ))
    if args.dry_run:
        if args.preset is not None:
            preview["preset"] = args.preset
        return preview
    return routing.apply_role_bindings(
        state, args.id, expected_revision=args.revision,
        bindings=preview["resolved_bindings"], preview_sha256=args.preview_sha256,
    )
