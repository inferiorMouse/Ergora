"""Project role selection for validated bundled workflows and formal templates."""

from ergora.configuration import role_contracts, routing
from ergora.definitions import workflows


def add_filter(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--template", choices=role_contracts.TEMPLATES, help="Limit roles to a formal template")
    group.add_argument("--preset", help="Limit roles to a bundled workflow preset")


def preset_roles(preset: str) -> set[str]:
    entry = workflows.presets_by_id().get(preset)
    if not entry:
        raise ValueError(f"Unknown bundled preset: {preset!r}")
    roles = set(entry["roles"])
    if not roles or not roles <= set(routing.template_roles()):
        raise ValueError(f"Preset {preset!r} lacks a complete set of configurable Agent roles")
    return roles


def role_matrix(state, args):
    matrix = routing.role_matrix(state, args.id, template=args.template)
    if args.preset is not None:
        roles = preset_roles(args.preset)
        matrix["preset"] = args.preset
        matrix["roles"] = [item for item in matrix["roles"] if item["role"] in roles]
    return matrix


def bind_roles(state, args, explicit_bindings):
    for spec in args.role_specs:
        role, binding = routing.parse_role_spec(spec)
        explicit_bindings[role] = binding
    tool_models = dict(routing.parse_tool_kv(item, label="tool-model") for item in args.tool_models) or None
    tool_efforts = dict(routing.parse_tool_kv(item, label="tool-effort") for item in args.tool_efforts) or None
    if args.preset is not None:
        rows = role_matrix(state, args)["roles"]
        outside = explicit_bindings.keys() - {row["role"] for row in rows}
        if outside:
            raise ValueError(f"Roles outside preset {args.preset!r}: {sorted(outside)}")
        if not explicit_bindings and (tool_models or tool_efforts):
            explicit_bindings = {row["role"]: row["binding"] for row in rows}
    preview = routing.preview_role_bindings(state, args.id, routing.RoleSwitchRequest(
        expected_revision=args.revision, template=args.template, bindings=explicit_bindings or None,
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
