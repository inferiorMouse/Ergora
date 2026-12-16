"""Tool catalog and project readiness; selection never changes the reference runtime."""

import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from copy import deepcopy
from pathlib import Path

import ergora.agents.backends as agent_backends
import ergora.agents.invocation as agents
import ergora.configuration.projects as projects
import ergora.improvement.kernel as kernel
import ergora.issues.backends as issue_backends
from ergora.agents import workflow_tools
from ergora.configuration import catalog as components
from ergora.execution.capabilities import execution_capability_matrix
from ergora.runtime import processes
from ergora.storage import urls
from ergora.storage.state import State


def installation_profiles() -> dict:
    return {"schema_version": 1, **deepcopy(components.INSTALLATION_PROFILES)}


def describe(tool: str) -> dict:
    if tool not in components.COMPONENTS:
        nodes = workflow_tools.catalog_nodes().get(tool)
        if nodes is None:
            raise ValueError(f"Unknown tool: {tool}")
        return _standalone_tool_entry(tool, nodes)
    return {"tool": tool, **deepcopy(components.COMPONENTS[tool])}


def _standalone_tool_entry(tool: str, nodes: list[dict]) -> dict:
    return {"tool": tool, "installed": True, "supported": True, "authentication": "not_applicable",
            "operations": [node["capability"] for node in nodes], "workflow_nodes": nodes}


def catalog() -> dict:
    result = {}
    workflow_nodes = workflow_tools.catalog_nodes()
    for layer, choices in components.CATALOG.items():
        result[layer] = []
        for tool in choices:
            component = components.COMPONENTS[tool]
            probe = component["probe"]
            if probe == "local":
                installed = True
            elif probe == "agent":
                installed = agents.available({"tool": tool}, Path.cwd())
            elif probe == "python-module":
                installed = importlib.util.find_spec(component["module"]) is not None
            elif probe in ("binding", "remote", "campaign"):
                installed = None
            else:
                raise ValueError(f"Unsupported component probe: {probe}")
            operations = component["operations"]
            supported = not component["platforms"] or sys.platform in component["platforms"]
            entry = {"tool": tool, "installed": installed if supported else False,
                     "supported": supported, "platform_note": "" if supported else component["platform_note"],
                     "authentication": "not_checked",
                     "operations": operations[layer] if layer in operations else operations["*"],
                     "capabilities": agents.TOOL_CAPABILITIES.get(tool, []),
                     "requires": agents.ROLE_CAPABILITIES.get(layer, []),
                     "configuration": components.configuration(layer, tool, sys.platform),
                     "note": component["note"], "installation": component["installation"]}
            if tool in workflow_nodes:
                entry["workflow_nodes"] = workflow_nodes[tool]
            if component["kind"] == "agent":
                entry["invocation_modes"] = list(agent_backends.supported_modes(tool))
            result[layer].append(entry)
    result["workflow"] = [_standalone_tool_entry(tool, nodes) for tool, nodes in workflow_nodes.items()
                          if tool not in components.COMPONENTS]
    return deepcopy(result)


def _local_check(binding: dict, repo: Path) -> dict:
    tool = binding["tool"]
    component = components.COMPONENTS[tool]
    supported = not component["platforms"] or sys.platform in component["platforms"]
    check = {"tool": tool, "installed": None, "version": "not_checked",
             "authentication": "not_checked", "connectivity": "not_checked",
             "task_availability": "not_checked", "supported": supported,
             "platform_note": "" if supported else component["platform_note"],
             "remediation": [], "probe_status": "not_requested"}
    if tool in ("manual", "sqlite", "urls"):
        check.update(installed=True, version=sqlite3.sqlite_version if tool == "sqlite" else "not_applicable",
                     authentication="not_required", connectivity="local", task_availability="available")
    elif component["kind"] == "agent":
        check.update(installed=agents.available(binding, repo), runtime="ergora-agent-invocation")
        check.update(agent_backends.for_binding(binding).diagnostics())
    elif component["kind"] == "issue-tracker":
        check.update(issue_backends.for_binding(binding).diagnostics())
    elif tool == "forgekernel":
        check.update(kernel.available(binding), runtime="native ForgeKernel campaign; candidate only")
        check["remediation"].append("Use the pinned Forge installer, verify its task, Claude credentials and GPU, then evaluate the candidate independently.")
    elif tool == "search-endpoint":
        check.update(authentication="not_required", version="not_applicable")
        check["remediation"].append("Probe tests TCP to the next hop only. Run a research query to verify search results.")
    elif tool == "reme":
        check["authentication"] = ("credentials_present" if os.environ.get(binding["token_env"]) else "credentials_missing") if binding.get("token_env") else "external"
        check["remediation"].append("Start the ReMe endpoint and set the named token environment variable if required; run memory sync to verify its protocol and authorization.")
    if not supported:
        check.update(installed=False, task_availability="unsupported")
        check["remediation"].append(check["platform_note"])
    elif check["installed"] is False or check["authentication"] == "credentials_missing":
        check["task_availability"] = "blocked"
        check["remediation"].append("Install the selected tool or correct its executable/environment binding before running this operation.")
    if check["version"] == "unsupported":
        check["task_availability"] = "blocked"
    return check


def public_research_addresses(binding: dict) -> list[tuple]:
    """Check explicit proxy configuration even when the endpoint bypasses it."""
    policy = urls.parse_proxy_policy(binding)
    try:
        addresses = urls.public_http_addresses(policy.proxy_url, label="research proxy") if policy.proxy_url else []
        if binding.get("tool") == "search-endpoint" or "endpoint" in binding:
            endpoint = binding.get("endpoint", "")
            proxy = urls.proxy_for(urls.parse_http_url(endpoint), policy)
            if proxy is None:
                return urls.public_http_addresses(endpoint, label="search endpoint")
            if not policy.proxy_url:
                return urls.public_http_addresses(proxy, label="research proxy")
        return addresses
    except ValueError:
        raise ValueError("Private research URLs over HTTP require explicit server opt-in") from None


def _connectivity_probe(binding: dict, *, require_public: bool = False) -> tuple[str, list[str]]:
    if require_public:
        family, _, _, _, address = public_research_addresses(binding)[0]
        return ("connectivity", [sys.executable, "-c",
            "import socket,sys; s=socket.socket(int(sys.argv[1]),socket.SOCK_STREAM); "
            "s.settimeout(30); s.connect((sys.argv[2],int(sys.argv[3]))); s.close()",
            str(int(family)), address[0], str(address[1])])
    endpoint = urls.parse_http_url(binding["endpoint"])
    proxy = urls.proxy_for(endpoint, urls.parse_proxy_policy(binding))
    if proxy:
        endpoint = urls.parse_http_url(proxy)
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    # DNS and TCP both run in the bounded child. No credentials or application data are sent.
    return ("connectivity", [sys.executable, "-c",
        "import socket,sys; socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=30).close()",
        endpoint.hostname, str(port)])


def _probe_value(dimension: str, output: Path) -> str:
    if dimension != "version":
        return "credentials_present" if dimension == "authentication" else "tcp_reachable"
    with (output / "stdout.txt").open("rb") as stream:
        content = stream.read(4096).decode("utf-8", errors="replace")
    match = re.search(r"\b[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?(?:[-+][A-Za-z0-9.-]+)?\b", content)
    return match.group() if match else "not_confirmed"


def _probe_check(check: dict, binding: dict, repo: Path, deadline: float, *, allow_private_research: bool) -> None:
    tool = binding["tool"]
    commands = []
    if check["installed"] and check["supported"] and components.COMPONENTS[tool]["kind"] == "agent":
        try:
            commands = agent_backends.for_binding(binding).probe_commands(repo)
        except (OSError, ValueError):
            check.update(installed=False, probe_status="failed", task_availability="blocked")
            return
    elif tool in ("reme", "search-endpoint"):
        require_public = tool == "search-endpoint" and not (allow_private_research and binding.get("allow_private"))
        try:
            commands.append(_connectivity_probe(binding, require_public=require_public))
        except ValueError:
            if tool == "search-endpoint" and not allow_private_research:
                raise
            check.update(connectivity="invalid_endpoint", probe_status="failed", task_availability="blocked")
            return
    _run_probes(commands, check, repo, deadline)


def _run_probes(commands, check, repo, deadline):
    if not commands:
        check["probe_status"] = "unsupported" if not check["supported"] else "not_applicable"
        return
    with tempfile.TemporaryDirectory(prefix="ergora-doctor-") as temporary:
        for index, (dimension, argv) in enumerate(commands):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                check["probe_status"] = "budget_exhausted"
                return
            try:
                output = Path(temporary) / str(index)
                result = processes.run(argv, repo, output, remaining)
                check["probe_status"] = result["status"]
                if result["status"] != "succeeded":
                    check[dimension] = "timed_out" if result["status"] == "timed_out" else "not_confirmed"
                    continue
                check[dimension] = _probe_value(dimension, output)
            except (OSError, ValueError):
                check.update(probe_status="failed")
                check[dimension] = "not_confirmed"


def doctor(state: State, project_id: str | dict, *, probe: bool = False, timeout: int = 5,
           allow_private_research: bool = True) -> dict:
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 30:
        raise ValueError("Doctor active probe timeout must be 1–30 seconds")
    project = state.project(project_id) if isinstance(project_id, str) else project_id
    configuration = projects.effective_configuration(project)
    checks = []
    local_results = {}
    for layer in components.CATALOG:
        resolved = configuration["layers"][layer]
        binding = resolved["binding"]
        if not resolved["validation"]["valid"]:
            checks.append({"layer": layer, "tool": binding["tool"], "installed": None,
                           "configuration_valid": False, "error": resolved["validation"]["error"],
                           "version": "not_checked", "authentication": "not_checked", "connectivity": "not_checked",
                           "task_availability": "blocked", "probe_status": "not_requested",
                           "remediation": ["Save an explicit compatible binding for this layer; inspect project config for its source."]})
            continue
        key = json.dumps(binding, sort_keys=True)
        if key not in local_results:
            local_results[key] = _local_check(binding, Path(project["repo"]))
        checks.append({"layer": layer, "configuration_valid": True, "source": resolved["source"],
                       **deepcopy(local_results[key])})
    deadline = None
    if probe:
        deadline = time.monotonic() + timeout
        active_results = {}
        for check in checks:
            if not check["configuration_valid"]:
                continue
            binding = configuration["layers"][check["layer"]]["binding"]
            key = json.dumps(binding, sort_keys=True)
            if key not in active_results:
                result = deepcopy(local_results[key])
                _probe_check(result, binding, Path(project["repo"]), deadline, allow_private_research=allow_private_research)
                active_results[key] = result
            check.update(deepcopy(active_results[key]))
    return {"schema_version": 1, "project": project["id"], "project_revision": project["revision"],
            "configuration_sha256": configuration["sha256"], "checks": checks,
            "execution_capabilities": execution_capability_matrix(deadline=deadline),
            "probe": {"requested": probe, "active_budget_seconds": timeout,
                      "scope": "local version/credential status TCP and local isolation checks; no model, service protocol or task acceptance"}}
