"""Offline review preparation and reporting commands."""

import re
from pathlib import Path

from ergora.definitions import bundles as definition_bundles
from ergora.interfaces.terminal import leaf_cli
from ergora.storage.git import GitMaterials
from ergora.storage.state import State


def _register_review_request_parsers(operations) -> None:
    reporting = operations.add_parser("report", help="Report reviewer coverage against the source, manifest and original run IDs")
    reporting.add_argument("project")
    reporting.add_argument("source", type=Path)
    reporting.add_argument("--source-kind", choices=("local", "external"), required=True)
    reporting.add_argument("--source-sha256", required=True)
    reporting.add_argument("--manifest", type=Path, required=True)
    reporting.add_argument("--manifest-digest", required=True)
    reporting.add_argument("--runs", type=Path, required=True, help="JSON object mapping exact instance paths to original run IDs; omitted members stay incomplete")
    reporting.add_argument("--finding-validation", type=Path, help="JSON selection of one finding and its original validation run")
    reporting.add_argument("--max-result-bytes", type=int, default=8_388_608)
    reporting.add_argument("--format", choices=("json", "markdown"), default="json")

    manual = operations.add_parser("manual", help="Prepare, verify and invoke individual read-only review leaves")
    leaves = manual.add_subparsers(dest="operation", required=True, metavar="ACTION")
    for name, description in (
        ("prepare-input", "Build a reviewer input from a verified source and frozen manifest"),
        ("verify-input", "Check a prepared input against its source and manifest digests offline"),
        ("run-input", "Verify the source binding and invoke one admitted reviewer"),
    ):
        operation = leaves.add_parser(name, help=description, description=description)
        if name == "run-input":
            operation.add_argument("project")
            leaf_cli.add_options(operation, execute=True)
        operation.add_argument("source", type=Path)
        operation.add_argument("--source-kind", choices=("local", "external"), required=True)
        operation.add_argument("--source-sha256", required=True)
        operation.add_argument("--manifest-digest", required=True)
        if name == "prepare-input":
            operation.add_argument("--manifest", type=Path, required=True)
            operation.add_argument("--instance", required=True)
            operation.add_argument("--max-prompt-bytes", type=int, required=True)
            operation.add_argument("--directory", type=Path, required=True)
        else:
            operation.add_argument("--input", dest="directory", type=Path, required=True, help="Prepared input directory")
            operation.add_argument("--input-digest", required=True)
    graph_task = leaves.add_parser("prepare-graph-task", help="Prepare exact local review task data for a gated graph")
    graph_task.add_argument("source", type=Path)
    graph_task.add_argument("--source-sha256", required=True)
    graph_task.add_argument("--manifest", type=Path, required=True)
    graph_task.add_argument("--manifest-digest", required=True)
    finding = leaves.add_parser("prepare-finding", help="Prepare a read-only input for one exact original review finding")
    finding.add_argument("project")
    finding.add_argument("source", type=Path)
    finding.add_argument("--source-kind", choices=("local", "external"), required=True)
    finding.add_argument("--source-sha256", required=True)
    finding.add_argument("--manifest", type=Path, required=True)
    finding.add_argument("--manifest-digest", required=True)
    finding.add_argument("--finding", type=Path, required=True, help="JSON selector for one original review response span")
    finding.add_argument("--validator-manifest", type=Path, required=True)
    finding.add_argument("--validator-manifest-digest", required=True)
    finding.add_argument("--max-prompt-bytes", type=int, required=True)
    finding.add_argument("--directory", type=Path, required=True)
    finding.add_argument("--max-result-bytes", type=int, default=8_388_608)


def register_review_parser(commands) -> None:
    from ergora.review import packets, partitions

    review = commands.add_parser("review", help="Collect review material and report original runs")
    review.set_defaults(command="review")
    operations = review.add_subparsers(dest="operation", required=True, metavar="ACTION")
    importer = operations.add_parser("import-preflight", help="Bind existing offline reports as unverified review evidence")
    importer.add_argument("--packet", type=Path, required=True)
    importer.add_argument("--output", type=Path, required=True)
    importer.add_argument("--sarif", type=Path, action="append", default=[])
    importer.add_argument("--checks", type=Path, action="append", default=[])
    importer.add_argument("--subject", choices=("packet", "head"), default="packet")
    importer.add_argument("--review-scope", choices=("static-only", "verified-ci"), default="static-only")
    preparing = operations.add_parser("prepare", help="Freeze a local Git diff and supporting material without a checkout")
    preparing.add_argument("--from-plan", type=Path, help="Read repository identity and frozen comparison from a review plan")
    preparing.add_argument("--slice", help="Primary slice ID from --from-plan, e.g. s0001")
    preparing.add_argument("--plan-sha256", help="Pin the original plan receipt to reuse its static analysis")
    planning = operations.add_parser("plan", help="Partition a local Git diff into proposed review slices")
    bundling = operations.add_parser("bundle-slices", help="Index slice results for an independent cross-subsystem audit")
    bundling.add_argument("--plan", type=Path, required=True)
    bundling.add_argument("--slice-result", type=Path, action="append", required=True, help="One slice result JSON, repeatable")
    bundling.add_argument("--output", type=Path, required=True, help="New directory for bundle.json, bundle.md and bundle.sha256")
    indexing = operations.add_parser("compaction-index", help="Index Python callers, clones and wrappers across review slices")
    indexing.add_argument("--repo", type=Path, required=True)
    indexing.add_argument("--out", type=Path, help="New directory for the index, review plan and exact slices")
    indexing.add_argument("--json", action="store_true", help="Print the complete index as JSON")
    health = operations.add_parser("repo-health", help="Audit a local Git revision without checking it out")
    health.add_argument("--repo", type=Path, required=True)
    health.add_argument("--rev", default="HEAD", help="Commit ID, unique abbreviation or local ref (default HEAD)")
    health.add_argument("--churn-days", type=int, help="Include path touches in the preceding N days at the revision")
    health.add_argument("--out", type=Path, help="New directory for the summary and optional details")
    health.add_argument("--json", action="store_true", help="Print the bounded summary as JSON")
    collecting = operations.add_parser("collect", help="Read one pull or merge request and its local objects using provider GET only")
    for operation in (preparing, collecting, planning):
        operation.add_argument("repository", type=Path)
        aliases = ["--output-dir"] if operation is planning else []
        operation.add_argument("--directory", *aliases, type=Path, required=True, help="New directory, never overwritten")
    for operation in (preparing, planning):
        operation.add_argument("--repository-id", required=operation is planning, help="Operator-asserted repository identity; required without --from-plan")
        operation.add_argument("--comparison", choices=("merge-base", "base"), default="merge-base" if operation is planning else None)
    for operation in (preparing, planning, indexing):
        ref = "commit ID or unique abbreviation" + ("" if operation is preparing else " or local ref")
        operation.add_argument("--base", required=operation is not preparing, help="Target " + ref)
        operation.add_argument("--head", required=operation is not preparing, help="Candidate " + ref)
    for operation in (preparing, collecting):
        operation.add_argument("--requirements", type=Path, required=True, help="Path to a UTF-8 requirements file")
        operation.add_argument("--context", action="append", default=[], help="Exact repository-relative caller/config file; repeatable")
        operation.add_argument("--evidence", action="append", type=Path, default=[], help="Operator-supplied UTF-8 check output; repeatable, not trusted automatically")
        operation.add_argument("--max-source-bytes", type=int, default=packets.DEFAULT_REVIEW_MAX_SOURCE_BYTES, help="Full Git material limit (default 5000000, up to 10000000); no truncation")
    collecting.add_argument("--binding", type=Path, required=True, help="GitHub/GitLab binding JSON; credentials only through token_env")
    collecting.add_argument("--number", required=True, help="Pull request number or project merge request iid")
    for operation in (planning, indexing):
        for key, default in partitions.DEFAULT_LIMITS.items():
            operation.add_argument("--" + key.replace("_", "-"), type=int, default=default)
    planning.add_argument("--emit-slices", action="store_true")
    inspect = operations.add_parser("inspect", help="Verify a local packet or external source bundle offline",
                                    description="Verify integrity offline. Git origin and check results are not authenticated.")
    inspect.add_argument("directory", type=Path, help="Packet or external source directory")
    inspect.add_argument("--sha256", help="Independent SHA-256 of packet.json or the outer source.json")
    inspect.add_argument("--full", action="store_true", help="Include all verified material instead of a summary")
    hotspots = operations.add_parser("hotspots", help="List changed Python branch hotspots in a review packet")
    hotspots.add_argument("directory", type=Path, help="Review packet directory or packet.json")
    hotspots.add_argument("--sha256", help="Expected review packet SHA-256")
    _register_review_request_parsers(operations)


def _handle_review_request(args) -> dict | str:
    import ergora.agents.review_requests as review_requests

    if args.operation in ("verify-input", "run-input"):
        verified = review_requests.verify(
            args.directory, input_digest=args.input_digest, source=args.source,
            source_kind=args.source_kind, source_sha256=args.source_sha256, manifest_digest=args.manifest_digest)
        return leaf_cli.run_input(args) if args.operation == "run-input" else verified
    operations = {
        "prepare-input": lambda: review_requests.prepare(
            args.source, source_kind=args.source_kind, source_sha256=args.source_sha256,
            manifest=args.manifest, manifest_digest=args.manifest_digest, instance=args.instance,
            destination=args.directory, max_prompt_bytes=args.max_prompt_bytes),
        "prepare-graph-task": lambda: review_requests.prepare_graph_task(
            args.source, source_sha256=args.source_sha256,
            manifest=args.manifest, manifest_digest=args.manifest_digest),
        "prepare-finding": lambda: review_requests.prepare_finding(
            State(args.home), args.project, args.source,
            source_kind=args.source_kind, source_sha256=args.source_sha256, manifest=args.manifest,
            manifest_digest=args.manifest_digest, finding=definition_bundles.read_json(args.finding),
            validator_manifest=args.validator_manifest, validator_manifest_digest=args.validator_manifest_digest,
            destination=args.directory, max_prompt_bytes=args.max_prompt_bytes, max_result_bytes=args.max_result_bytes),
    }
    if args.operation in operations:
        return operations[args.operation]()
    output = review_requests.report(
        State(args.home), args.project, args.source,
        source_kind=args.source_kind, source_sha256=args.source_sha256, manifest=args.manifest,
        manifest_digest=args.manifest_digest, runs=definition_bundles.read_json(args.runs),
        max_result_bytes=args.max_result_bytes, finding_validation=args.finding_validation)
    if args.format == "markdown":
        return review_requests.markdown(output)
    return output


def _interactive_ref(reader: GitMaterials, value: str) -> str:
    if re.fullmatch(r"[a-fA-F0-9]{4,64}", value):
        return value
    from ergora.review.topology import resolve_revision

    return resolve_revision(reader, value)


def _repo_health(args) -> str:
    from ergora.identity import canonical_json_bytes
    from ergora.review.topology import repo_health

    report = repo_health(args.repo, args.rev, churn_days=args.churn_days, out_dir=args.out)
    if args.json:
        return canonical_json_bytes(report).decode()
    counts = report["counts"]
    return (f"{report['revision']} ({counts['files']} files, Python coverage {report['coverage']['status']})\n"
            f"{counts['dependency_components']['directory']} directory cycles, "
            f"{counts['micro_modules']} micro modules, {counts['large_modules']} large modules, "
            f"{counts['parameter_bundles']} parameter bundles\n")


def _review_plan(args) -> dict | str:
    from ergora.review import partitions
    from ergora.review.compaction_index import build_compaction_index

    limits = {key: getattr(args, key) for key in partitions.DEFAULT_LIMITS}
    repo = args.repository if args.operation == "plan" else args.repo
    reader = GitMaterials(repo.expanduser().absolute())
    base, head = _interactive_ref(reader, args.base), _interactive_ref(reader, args.head)
    if args.operation == "plan":
        from ergora.review.tiering import SLICE_HINT

        selection = partitions.ReviewRange(args.repository_id, base, head, args.comparison)
        return partitions.plan(args.repository, selection, destination=args.directory,
                               emit_slices=args.emit_slices, **limits) | {"hint": SLICE_HINT}
    index = build_compaction_index(repo, base, head, out_dir=args.out, limits=limits)
    if args.json:
        return index
    return (f"{index['base']}..{index['head']}\n"
            f"{index['slice_count']} slices, {index['stats']['python_files']} Python files, "
            f"{len(index['dead_candidates'])} dead candidates, {len(index['clone_clusters'])} clone clusters, "
            f"{len(index['shallow_wrappers'])} shallow wrappers\n")


def handle_review(args) -> dict | str:
    from ergora.review import packets, sources

    if args.operation == "import-preflight":
        from ergora.review import preflight

        return preflight.import_preflight(args.packet, args.output, sarif=args.sarif, checks=args.checks,
                                          selection=(args.subject, args.review_scope))
    if args.operation in ("plan", "compaction-index", "repo-health"):
        return _repo_health(args) if args.operation == "repo-health" else _review_plan(args)
    if args.operation == "bundle-slices":
        from ergora.review.map_bundle import bundle_slices

        return bundle_slices(args.plan, args.slice_result, args.output)
    if args.operation == "inspect":
        return sources.inspect(args.directory, sha256=args.sha256, full=args.full)
    if args.operation == "hotspots":
        from ergora.review.hotspot_tool import render

        path = args.directory
        return render(path.parent if path.name == "packet.json" and path.is_file() else path, sha256=args.sha256) + "\n"
    if args.operation in ("prepare-input", "prepare-graph-task", "prepare-finding", "verify-input", "run-input", "report"):
        return _handle_review_request(args)
    if args.operation in ("collect", "prepare"):
        material = packets.Material(requirements=args.requirements, destination=args.directory, context_paths=args.context,
                        evidence=args.evidence, max_source_bytes=args.max_source_bytes)
        if args.operation == "collect":
            output = sources.collect(definition_bundles.read_json(args.binding), args.number, args.repository, **material)
        elif (args.from_plan is None) != (args.slice is None):
            raise ValueError("--from-plan and --slice must be supplied together")
        elif args.from_plan is not None:
            from ergora.review.partitions import prepare_slice

            output = prepare_slice(args.repository, args.from_plan, args.slice, repository_id=args.repository_id,
                                   base=args.base, head=args.head, comparison=args.comparison,
                                   plan_sha256=args.plan_sha256, material=material)
        else:
            if args.plan_sha256 is not None:
                raise ValueError("--plan-sha256 requires --from-plan and --slice")
            if None in (args.repository_id, args.base, args.head):
                raise ValueError("Review prepare requires --repository-id, --base and --head without --from-plan")
            output = packets.prepare(args.repository, repository_id=args.repository_id, base=args.base,
                                     head=args.head, comparison=args.comparison or "merge-base", **material)
        return output
    raise ValueError(f"Unsupported review operation: {args.operation!r}")
