"""CLI subcommands for local GPU leases, cluster allocators and read-only remote GitHub tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ergora.issues.remote_readonly import (
    DEFAULT_GITHUB_API_URL,
    DEFAULT_GITHUB_TOKEN_ENV,
    GitHubReadOnlyTool,
    build_readonly_binding,
)
from ergora.runtime.gpu import cluster_allocators
from ergora.stdio import emit_json


def _emit_json(payload: Any, code: int = 0) -> int:
    emit_json(payload)
    return code


def register_cluster_parser(commands: Any) -> None:
    cluster = commands.add_parser(
        "cluster",
        help="Inspect cluster jobs and capacity",
    )
    cluster_ops = cluster.add_subparsers(dest="operation", required=True)

    list_cmd = cluster_ops.add_parser("list", help="List built-in allocators (and opt-in owner-only local plugins)")
    list_cmd.add_argument(
        "--enable-plugins",
        action="store_true",
        help="Opt in to loading entry-point and strictly owner-only (0o700/0o600) local allocator plugins",
    )
    list_cmd.add_argument("--plugin-dir", type=Path, help="Override local plugin directory (requires --enable-plugins)")

    probe_cmd = cluster_ops.add_parser("probe", help="Check CLI availability for one cluster allocator")
    probe_cmd.add_argument("allocator", help="Allocator ID (e.g. slurm, k8s, or opt-in local plugin ID)")
    probe_cmd.add_argument("--enable-plugins", action="store_true")
    probe_cmd.add_argument("--plugin-dir", type=Path)

    release_cmd = cluster_ops.add_parser(
        "job-release",
        help="Observe whether a cluster job's compute resources are confirmed released",
    )
    release_cmd.add_argument("allocator", help="Allocator ID (e.g. slurm, k8s, or opt-in local plugin ID)")
    release_cmd.add_argument("job_id", help="Exact cluster job ID or Kubernetes Job name")
    release_cmd.add_argument("--scope", help="Slurm cluster (-M), Kubernetes namespace (-n), or plugin region")
    release_cmd.add_argument("--timeout", type=float, default=30.0)
    release_cmd.add_argument("--enable-plugins", action="store_true")
    release_cmd.add_argument("--plugin-dir", type=Path)

    quota_cmd = cluster_ops.add_parser("quota", help="Observe partition, namespace, or pool capacity")
    quota_cmd.add_argument("allocator", help="Allocator ID (e.g. slurm, k8s, or opt-in local plugin ID)")
    quota_cmd.add_argument("--scope", help="Slurm partition (-p), Kubernetes namespace (-n), or plugin region")
    quota_cmd.add_argument("--timeout", type=float, default=30.0)
    quota_cmd.add_argument("--enable-plugins", action="store_true")
    quota_cmd.add_argument("--plugin-dir", type=Path)


def register_remote_github_parser(commands: Any) -> None:
    gh = commands.add_parser(
        "remote-github",
        help="Read GitHub repositories, issues, pull requests and refs",
    )
    gh.set_defaults(command="remote-github")
    gh_ops = gh.add_subparsers(dest="operation", required=True)
    for op_name, op_help in (
        ("diagnostics", "Check the GitHub binding and credential status"),
        ("repo", "Read native repository identity and SHA-256 receipt"),
        ("issue", "Read one GitHub issue as immutable read-only context"),
        ("pr", "Read one GitHub pull request and its verified head/base commits"),
        ("refs", "Read exact commit SHAs for two named branches"),
    ):
        sub = gh_ops.add_parser(op_name, help=op_help)
        sub.add_argument("--repo", required=True, help="GitHub repository slug in 'owner/repo' form")
        sub.add_argument("--api-url", default=DEFAULT_GITHUB_API_URL, help="GitHub REST API base URL")
        sub.add_argument(
            "--allow-custom-api-url",
            action="store_true",
            help="Allow a GitHub Enterprise HTTPS URL or loopback HTTP URL for testing",
        )
        sub.add_argument("--token-env", default=DEFAULT_GITHUB_TOKEN_ENV, help="Env var holding read-only token")
        sub.add_argument("--api-version", default="2022-11-28", help="GitHub REST API version header")
        if op_name == "issue":
            sub.add_argument("issue_id", help="GitHub issue number")
        elif op_name == "pr":
            sub.add_argument("number", help="GitHub pull request number")
        elif op_name == "refs":
            sub.add_argument("head_branch", help="Head branch name")
            sub.add_argument("--base", default="main", help="Base branch name (default: main)")


def handle_cluster(args: Any) -> int:
    """Run cluster inspection under ``ergora ops cluster``."""
    enable_plugins = bool(getattr(args, "enable_plugins", False))
    plugin_dir = getattr(args, "plugin_dir", None)
    if plugin_dir is not None and not enable_plugins:
        raise ValueError("--plugin-dir requires explicit --enable-plugins opt-in")

    allocators, plugin_errors = cluster_allocators.discover_allocators(
        include_plugins=enable_plugins,
        plugin_dir=plugin_dir,
    )
    if args.operation == "list":
        payload = {
            "schema_version": 1,
            "plugins_enabled": enable_plugins,
            "allocators": [
                {"name": name, "description": adapter.description} for name, adapter in sorted(allocators.items())
            ],
            "plugin_errors": plugin_errors,
        }
        return _emit_json(payload)

    adapter = allocators.get(args.allocator)
    if adapter is None:
        available = ", ".join(sorted(allocators))
        hint = "" if enable_plugins else " (pass --enable-plugins to load validated local plugins)"
        raise ValueError(f"Unknown cluster allocator {args.allocator!r}; available: {available}{hint}")

    if args.operation == "probe":
        result = adapter.probe()
        return _emit_json(result, 0 if result.get("available") else 1)
    if args.operation == "job-release":
        obs = adapter.observe_job_release(args.job_id, scope=args.scope, timeout=args.timeout)
        code = 0 if obs.release_verdict in ("released", "not_allocated") else 1
        return _emit_json(obs.to_dict(), code)
    if args.operation == "quota":
        snapshot = adapter.observe_quota(scope=args.scope, timeout=args.timeout)
        return _emit_json(snapshot.to_dict())
    raise ValueError(f"Unsupported cluster operation: {args.operation!r}")


def handle_remote_github(args: Any) -> int:
    """Run GitHub inspection under ``ergora tools remote-github``."""
    binding = build_readonly_binding(
        args.repo,
        api_url=args.api_url,
        token_env=args.token_env,
        api_version=args.api_version,
        allow_custom_api_url=bool(getattr(args, "allow_custom_api_url", False)),
    )
    tool = GitHubReadOnlyTool(binding, token_env_hint=args.token_env)
    if args.operation == "diagnostics":
        result = tool.diagnostics()
        result["remediation"] = ["Use tools remote-github repo to verify read access."]
        return _emit_json(result)
    if args.operation == "repo":
        return _emit_json(tool.inspect_repository())
    if args.operation == "issue":
        return _emit_json(tool.inspect_issue(args.issue_id))
    if args.operation == "pr":
        return _emit_json(tool.inspect_pull_request(args.number))
    if args.operation == "refs":
        return _emit_json(tool.inspect_branch_refs(args.head_branch, args.base))
    raise ValueError(f"Unsupported remote-github operation: {args.operation!r}")


def register_gpu_pool_parser(commands) -> None:
    pool = commands.add_parser("gpu-pool", help="Manage local GPU leases")
    pool_operations = pool.add_subparsers(dest="operation", required=True)
    for name, description in (
        ("inspect", "Inspect pool status or a specific lease"),
        ("request", "Submit a GPU lease request"),
        ("cancel", "Cancel a pending request by ID and origin"),
        ("release", "Release a lease with supporting proof"),
        ("reconcile", "Reconcile a lease by ID"),
        ("close", "Close the GPU pool session"),
    ):
        operation = pool_operations.add_parser(name, help=description)
        operation.add_argument("--config", required=True)
        if name == "inspect":
            operation.add_argument("--session-id", help="Inspect a lease in this original closed session")
        if name == "request":
            operation.add_argument("--request", required=True)
        if name == "cancel":
            operation.add_argument("--request-id", required=True)
            operation.add_argument("--origin", required=True)
        if name in ("inspect", "release", "reconcile"):
            operation.add_argument("--lease-id", required=name != "inspect")
        if name == "release":
            operation.add_argument("--proof", required=True)


def handle_gpu_pool(args) -> int:
    from ergora.runtime.gpu import gpu_pool as local_gpu_pool
    from ergora.storage.assets import decode_record, read_regular_bytes

    def document(path):
        return decode_record(read_regular_bytes(Path(path), max_bytes=local_gpu_pool.FRAME_LIMIT))

    configuration = document(args.config)
    if args.operation == "inspect" and (args.session_id is not None or args.lease_id is not None):
        if args.session_id is None or args.lease_id is None:
            raise ValueError("Closed release inspection requires both --session-id and --lease-id")
        output = local_gpu_pool.observe_closed_release(configuration, args.session_id, args.lease_id)
    else:
        pool = local_gpu_pool.LocalGpuPool.connect(configuration)
        operations = {
            "inspect": pool.inspect,
            "request": lambda: pool.request(document(args.request)),
            "cancel": lambda: pool.cancel(args.request_id, document(args.origin)),
            "release": lambda: pool.release(args.lease_id, document(args.proof)),
            "reconcile": lambda: pool.reconcile(args.lease_id),
            "close": pool.close,
        }
        output = operations[args.operation]()
    code = 1 if output["status"] in ("unavailable", "rejected", "unknown") else 0
    return _emit_json(output, code)
