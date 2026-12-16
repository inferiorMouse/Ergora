"""Operator-only warnings about observed losses of requested isolation."""

from typing import Any

_STRONG = ("strict", "bwrap", "auto_bwrap_or_fallback")
_UNCONFINED = ("host", "none", "off", "isolated_env", "advisory", "not enforced", "unavailable")


def _downgrade(requested: object, controls: dict, *, network: bool = False) -> dict | None:
    if requested in _UNCONFINED:
        return None
    effective = controls.get("effective_isolation") or controls.get("effective")
    if not effective and controls.get("status") in _UNCONFINED:
        effective = controls["status"]
    landlock = isinstance(effective, str) and effective.startswith("landlock")
    strong = requested in _STRONG or requested == "landlock ABI >= 4 and seccomp"
    confinement = strong or requested == "landlock"
    lost = confinement and (effective in _UNCONFINED or controls.get("confinement_enforced") is False)
    abi = controls.get("abi_version")
    network_lost = (network or strong) and (
        controls.get("network_isolated") is False or effective in _UNCONFINED
        or (landlock and (controls.get("network_isolated") is not True or (type(abi) is int and abi < 4)))
    )
    if not (lost or network_lost or (requested in _STRONG and landlock)):
        return None
    return {"requested": requested or "network isolation", "effective": effective or "reduced confinement",
            "network_isolation_lost": network_lost, **({"abi_version": abi} if type(abi) is int else {})}


def worker_warning(record: dict, result: dict) -> dict | None:
    """Consume the local worker's verified isolation.json controls before benchmark projection."""
    binding = record["binding"]
    if binding["capability"] != "job.local":
        return None
    intent = binding["intent"]
    requested = intent.get("isolation")
    if requested in (None, "auto_bwrap_or_fallback") and intent.get("qualified_cpu_profile") == "bwrap":
        requested = "bwrap"
    return _downgrade(requested, result, network=intent.get("network_isolated") is True)


def record(admission: dict[str, Any], path: str, loss: dict | None, *, phase: str = "worker") -> None:
    if not loss:
        return
    diagnostics = admission.setdefault("diagnostics", [])
    diagnostic = next((item for item in diagnostics if item.get("code") == "isolation_degraded"), None)
    if diagnostic is None:
        diagnostic = {"code": "isolation_degraded", "severity": "warning", "observations": []}
        diagnostics.append(diagnostic)
    row = {"phase": phase, "path": path, **loss}
    observations = diagnostic["observations"]
    if row not in observations:
        observations.append(row)
    changes = {f"{item['requested']} -> {item['effective']}" +
               (" (network isolation lost)" if item["network_isolation_lost"] else "") for item in observations}
    diagnostic["message"] = "Reduced isolation for " + ", ".join(sorted({r["path"] for r in observations})) + " — " + ", ".join(sorted(changes))


def warn_degraded_isolation(admission: dict) -> None:
    for path, row in sorted(admission.get("execution_capabilities", {}).items()):
        requested = row.get("requested")
        network = row.get("requested_network_isolated") is True
        if isinstance(requested, dict):
            network = network or requested.get("network_isolated") is True
            requested = requested.get("isolation")
        if isinstance(row.get("effective"), dict):
            row = row["effective"]
        record(admission, path, _downgrade(requested, row, network=network), phase="admission")
