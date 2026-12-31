"""Integration checks for measurement custody and independent workspace review."""

import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
from fixtures.autopilot_support import (
    measure_request,
    measurement_contract,
    mutate_run,
    trial_review,
    use_host_acceptance_abi,
    workspace_reply,
)
from fixtures.git_support import commit_files, init_git_repo
from fixtures.task_mcp_support import checkout, external_grant, git, make_scoped, run_client, stdio_session

from ergora.agents.backend_adapters import antigravity, grant_walk
from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.agents.mcp import audit, resources, scope, server
from ergora.agents.mcp.view import ResourceView
from ergora.autopilot import handoff
from ergora.autopilot.attempts import _agent_receipts, _completion
from ergora.autopilot.coordination import engine, observer_input
from ergora.autopilot.inputs import _admission, _views
from ergora.autopilot.policy import profiles, trial_custody
from ergora.autopilot.state import _events, _measurements, _projections, _rounds, _store, external_ops
from ergora.autopilot.workspace.execution import rollback, sandbox
from ergora.autopilot.workspace.git import identity
from ergora.autopilot.workspace.receipts import acceptance, capture, catalog, seal
from ergora.configuration import projects
from ergora.definitions import workflows
from ergora.evidence import experiments, mcp_cleanup
from ergora.identity import canonical_json_bytes, canonical_sha256
from ergora.improvement import shared_cases
from ergora.interfaces import cli
from ergora.interfaces.terminal import measurement_provider
from ergora.runtime import landlock
from ergora.runtime.jobs import JobHandle
from ergora.storage import blobs
from ergora.storage.artifacts import LocalReadOnlyArtifactStore
from ergora.storage.state import State


@pytest.mark.parametrize(("override", "message"), [
    ({"read_only_detached": 1}, "boolean"), ({"read_only_detached": "true"}, "boolean"),
    ({"read_only_detached": None}, "boolean"), ({"isolation": "workspace"}, "detached-worktree"),
    ({"packager_sha256": "a" * 64}, "packager_sha256"), ({"verifier_sha256": "a" * 64}, "verifier_sha256"),
    ({"acceptance_profile": "read_only_detached"}, "acceptance_profile"), ({"min_abi": 1}, "min_abi"),
])
def test_detached_opt_in_has_no_operator_control_over_derived_fields(override, message):
    assert profiles._normalize_acceptance_command({"argv": ["true"]})["read_only_detached"] is False
    with pytest.raises(ValueError, match=message):
        profiles._normalize_acceptance_command({"argv": ["true"], "read_only_detached": True, **override})


@pytest.fixture
def packaging_workspace(tmp_path):
    state, repo = State(tmp_path / "state"), tmp_path / "candidate"
    head = init_git_repo(repo, {"product": "contents"})
    script = tmp_path / "check.py"
    script.write_text("from pathlib import Path\nassert Path('product').read_text() == 'contents'\n")
    config = {"workspace_dir": str(repo), "acceptance_command": {
        "read_only_detached": True, "isolation": "detached-worktree", "argv": [sys.executable, "-I", "-B", str(script)],
    }}
    return state, repo, head, script, config


@pytest.mark.parametrize("invalid", ["trial", "measurement", "interpreter", "no-I", "no-B", "relative", "candidate",
                                     "symlink", "directory"])
def test_detached_packager_rejects_incompatible_authority_before_git(packaging_workspace, monkeypatch, invalid):
    state, repo, _, script, config = packaging_workspace
    argv = config["acceptance_command"]["argv"]
    admission = {}
    if invalid == "trial":
        admission["trial_roles"] = {"writer": "execute"}
    elif invalid == "measurement":
        admission["measurement_contract"] = {}
    elif invalid == "interpreter":
        argv[0] = "python"
    elif invalid in ("no-I", "no-B"):
        argv.remove(invalid[2:])
    elif invalid == "relative":
        argv[3] = script.name
    elif invalid == "candidate":
        argv[3] = str(repo / "product")
    elif invalid == "symlink":
        link = script.with_name("symlink.py")
        try:
            link.symlink_to(script)
        except OSError as error:
            if sys.platform == "win32" and error.winerror == 1314:
                pytest.skip("Creating a symlink requires a Windows symlink grant")
            raise
        argv[3] = str(link)
    else:
        argv[3] = str(script.parent)
    monkeypatch.setattr(identity, "_run_git", lambda *a, **kw: pytest.fail("inspected candidate"))
    with pytest.raises(ValueError, match="read_only_detached|ordinary files"):
        _admission.attach_workspace_admission(state, config, {}, admission)


@pytest.mark.parametrize("abi", [1, 2, 3, 4, 6])
def test_detached_tier_is_frozen_and_failed_probe_never_retries(packaging_workspace, monkeypatch, abi):
    state, repo, _, script, config = packaging_workspace
    probe = landlock.LandlockProbe(True, abi, "linux", "x86_64", landlock._abi_fs_mask(abi), "")
    monkeypatch.setattr(landlock, "probe_landlock", lambda: probe)
    attempted = []

    def deny(*, min_abi, read_only, excluded_roots):
        attempted.append((min_abi, read_only, excluded_roots))
        return False, "installation failed"

    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", deny)
    monkeypatch.setattr(identity, "_run_git", lambda *a, **kw: pytest.fail("inspected candidate"))
    floor = 4 if abi >= 4 else 1
    with pytest.raises(ValueError, match="installation failed"):
        _admission.attach_workspace_admission(state, config, {}, {})
    assert attempted == [(floor, True, (repo,))]
    spec = {**config["acceptance_command"], "min_abi": 4 if floor == 1 else 1,
            "packager_sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "acceptance_profile": "read_only_detached"}
    assert sandbox.should_skip_candidate_git_for_acceptance(repo, spec)
    assert len(attempted) == 1


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_detached_default_keeps_strict_abi_before_git(packaging_workspace, monkeypatch):
    state, repo, _, _, config = packaging_workspace
    del config["acceptance_command"]["read_only_detached"]
    if (landlock.probe_landlock().abi_version or 0) >= 4:
        monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 1, "linux", "", 8191, ""))
    monkeypatch.setattr(identity, "_run_git", lambda *a, **kw: pytest.fail("inspected candidate"))
    with pytest.raises(ValueError, match="requires Linux Landlock ABI >= 4"):
        _admission.attach_workspace_admission(state, config, {}, {})
    assert sandbox.should_skip_candidate_git_for_acceptance(repo, config["acceptance_command"])


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.parametrize("stage", ["post-tree", "registration", "publication"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_detached_journal_recovery_requires_completed_observation(packaging_workspace, tmp_path, monkeypatch, stage, exit_code):
    state, repo, head, script, config = packaging_workspace
    script.write_text(script.read_text() + f"raise SystemExit({exit_code})\n")
    admission = {}
    _admission.attach_workspace_admission(state, config, {}, admission)
    spec = admission["acceptance_command"]
    directory = tmp_path / "run"
    directory.mkdir()
    request = identity.CaptureRequest("root/pack", "packaging", 1, head, head, None, acceptance_command=spec)

    def crash(*args, **kwargs):
        raise RuntimeError("interrupted")

    post_observed = stage != "post-tree"
    with monkeypatch.context() as crash_point:
        if stage == "publication":
            crash_point.setattr(seal.ws_evidence, "_link_exclusive_sealed", crash)
        elif post_observed:
            crash_point.setattr(seal, "_register_workspace_capture", crash)
        else:
            crash_point.setattr(acceptance.ws_manifest, "_observe_post_tree", crash)
        with pytest.raises(RuntimeError, match="interrupted"):
            capture.capture_round_evidence(directory, repo, request)
    path = acceptance._acceptance_outcome_path(directory, "packaging")
    journal = json.loads(path.read_bytes())
    assert journal["post_observed"] is post_observed and journal["executed"]
    assert journal["exit_code"] == exit_code
    assert journal["packager_sha256"] == hashlib.sha256(script.read_bytes()).hexdigest()
    if post_observed:
        assert journal["capture_context"]["post_acceptance_status_ok"] is True
        for altered in ({"writable_grants": 1}, {"exit_code": 1 - exit_code}, {"sandbox_err": "unconfirmed"},
                        {"capture_context": {**journal["capture_context"], "git_status_short": None}}):
            path.write_bytes(canonical_json_bytes({**journal, **altered}))
            with pytest.raises(ValueError, match="differs from the observed execution"):
                seal.recover_and_load_round_capture(directory, instance="root/pack", agent_run_id="packaging")
        path.write_bytes(canonical_json_bytes(journal))
    script.unlink()
    monkeypatch.setattr(landlock, "probe_landlock", lambda: pytest.fail("probed kernel during recovery"))
    receipt, artifact = seal.recover_and_load_round_capture(directory, instance="root/pack", agent_run_id="packaging")
    assert not path.exists()
    check = receipt["acceptance_check"]
    assert all(check[key] == journal[key] for key in (
        "isolation", "packager_sha256", "requested_isolation", *acceptance.CONTROL_FIELDS,
    ))
    verdict = ("passed" if exit_code == 0 else "rejected") if post_observed else "inconclusive"
    assert check["passed"] is (verdict == "passed")
    assert acceptance.producer_acceptance_verdict(receipt, spec, "packaging") == verdict
    assert seal.load_verified_round_capture(directory, instance="root/pack", agent_run_id="packaging") == (receipt, artifact)
    if stage == "publication":
        assert receipt["workspace_repo_view"] == journal["prepared_receipt"]["workspace_repo_view"]
        assert "workspace_repo_view_skipped" not in receipt
        node = {"workspace_receipt": receipt, "workspace_artifact": artifact, "last_run_id": "packaging", "completed_round": 1}
        run = {"node_states": {"root/pack": node}, "config": {"workspace_dir": str(repo)}}
        leaf = {"path": "root/pack", "permissions": {"write": ["workspace"], "shell": True}}
        assert _completion.verify_completed_workspace_leaf(directory, run, leaf) == (receipt, artifact)


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.parametrize("stage", ["snapshot", "publication"])
@pytest.mark.parametrize("dirty", [True, False])
def test_detached_journal_keeps_later_dirty_or_failed_git_status(packaging_workspace, tmp_path, monkeypatch, dirty, stage):
    state, repo, head, _, config = packaging_workspace
    admission = {}
    _admission.attach_workspace_admission(state, config, {}, admission)
    spec = admission["acceptance_command"]
    directory = tmp_path / "run"
    directory.mkdir()
    request = identity.CaptureRequest("root/pack", "packaging", 1, head, head, None, acceptance_command=spec)
    execute = acceptance._run_acceptance_command
    publish = seal.ws_evidence._link_exclusive_sealed

    def after_observation(*args, **kwargs):
        result = execute(*args, **kwargs)
        assert result[0]["passed"]
        if dirty:
            (repo / "late-change").write_text("changed after the command")
        else:
            cut.setattr(identity, "_run_git", lambda *a, **kw: (False, "", False, "unavailable"))
        return result

    def crash_before_report(path, *args, **kwargs):
        if stage == "snapshot" or path.name == "ws-packaging.md":
            raise RuntimeError("interrupted before report")
        return publish(path, *args, **kwargs)

    with monkeypatch.context() as cut:
        cut.setattr(acceptance, "_run_acceptance_command", after_observation)
        if stage == "snapshot":
            cut.setattr(capture, "_snapshot", crash_before_report)
        else:
            cut.setattr(seal.ws_evidence, "_link_exclusive_sealed", crash_before_report)
        with pytest.raises(RuntimeError, match="interrupted before report"):
            capture.capture_round_evidence(directory, repo, request)
    recovered, _ = seal.recover_and_load_round_capture(directory, instance="root/pack", agent_run_id="packaging")
    assert bool(recovered["git_status_short"]) is dirty
    assert recovered["post_acceptance_status_ok"] is dirty
    assert not recovered["acceptance_check"]["passed"]
    assert not acceptance.producer_acceptance_passed(recovered, spec, "packaging")


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.parametrize("change", ["original", "argv", "mode", "staged", "verifier_inputs", "reused_check"])
def test_detached_packager_rechecks_frozen_script_and_grants(packaging_workspace, tmp_path, monkeypatch, change):
    state, repo, head, script, config = packaging_workspace
    admission = {}
    _admission.attach_workspace_admission(state, config, {}, admission)
    spec = admission["acceptance_command"]
    if change == "original":
        script.write_text("print('changed')\n")
    elif change in ("verifier_inputs", "reused_check"):
        spec[change] = {"head": head, "post_head": head}
    execute = sandbox._execute_acceptance_subprocess

    def tamper(launch, argv):
        if change == "argv":
            argv.append("unexpected")
        else:
            launch.packager.chmod(0o600)
            if change == "staged":
                launch.packager.write_text("print('changed')\n")
                launch.packager.chmod(0o400)
        return execute(launch, argv)

    monkeypatch.setattr(sandbox, "_execute_acceptance_subprocess", tamper)
    monkeypatch.setattr(sandbox._Launcher, "run", lambda *a: pytest.fail("launched changed package check"))
    directory = tmp_path / "run"
    directory.mkdir()
    request = identity.CaptureRequest("root/pack", "packaging", 1, head, head, None, acceptance_command=spec)
    with pytest.raises(ValueError, match="frozen admission|admitted launcher|pinned bytes|without measurement"):
        capture.capture_round_evidence(directory, repo, request)


@pytest.mark.parametrize(("profile", "abi", "floor"), [
    ("strict_acceptance", 4, 4), ("read_only_detached", 1, 1), ("read_only_detached", 2, 1),
    ("read_only_detached", 3, 1), ("read_only_detached", 4, 4), ("read_only_detached", 6, 4),
    ("pinned_offline_verifier", 1, 1), ("pinned_offline_verifier", 6, 4),
])
def test_producer_rejects_missing_or_contradictory_isolation(tmp_path, profile, abi, floor):
    packaging = profile == "read_only_detached"
    read_only = profile != "strict_acceptance"
    spec = {"argv": [sys.executable, "-I", "-B", str(tmp_path / "check.py")], "acceptance_profile": profile,
            "isolation": "detached-worktree", "read_only_detached": packaging, "min_abi": floor,
            "expose_output": False, "timeout_seconds": 3}
    if read_only:
        spec["packager_sha256" if packaging else "verifier_sha256"] = "a" * 64
    staged = {**spec, "verifier_inputs": {"contract": "c" * 64}} if profile == "pinned_offline_verifier" else spec
    head = "f" * 40
    receipt = {"round_end_head": head, "git_status_ok": True, "git_status_short": [], "post_acceptance_status_ok": True}
    check = {
        **acceptance._acceptance_base_receipt(staged, head),
        "passed": True, "executed": True, "sandboxed": True, "tree_clean": True, "wall_timed_out": False, "exit_code": 0,
        "workspace_sha256": "d" * 64, "post_head": head, "observed_abi": abi, "min_abi": floor,
        "read_only_seccomp": read_only, "writable_grants": 0 if read_only else 3,
        "network_enforcement": "landlock_tcp+seccomp" if floor == 4 else "seccomp",
        "handled_access_fs": 0x1fff if abi == 1 else 0x3fff if abi == 2 else 0x7fff,
        "handled_access_net": 3 if floor == 4 else 0, "effective_isolation": f"landlock_v{floor}_seccomp",
    }

    def passed(observed):
        return acceptance.producer_acceptance_passed({**receipt, "acceptance_check": observed}, spec, "writer")

    assert passed(check)
    if profile == "strict_acceptance":
        run = {"admission": {"acceptance_command": spec}}
        rejected = {**check, "passed": False, "exit_code": 1, "reason": "nonzero_exit:1"}
        candidate = {**receipt, "round_start_head": "e" * 40, "acceptance_check": rejected, "workspace_repo_view": {"commit": head}}
        _rounds.require_conclusive_check(run, candidate, {})
        rejected["effective_isolation"] = "landlock_v1_seccomp"
        with pytest.raises(ValueError, match="Inconclusive"):
            _rounds.require_conclusive_check(run, candidate, {})
    for key in ("requested_isolation", *acceptance.CONTROL_FIELDS):
        assert not passed({k: v for k, v in check.items() if k != key}), key
    for key, value in (
        ("effective_isolation", "landlock_v1_seccomp" if floor == 4 else "landlock_v4_seccomp"),
        ("requested_isolation", "unknown"), ("read_only_seccomp", not read_only), ("writable_grants", 1 if read_only else 0),
        ("network_enforcement", "unknown"), ("handled_access_fs", 0), ("handled_access_net", 1), ("observed_abi", True),
        ("min_abi", True), ("tree_clean", False), ("limit_reason", "max_pids"), ("wall_timed_out", True),
        ("post_head", "other"), ("exit_code", False),
    ):
        assert not passed({**check, key: value}), key
    if packaging:
        assert not passed({**check, "writable_grants": False})
        assert not passed({**check, "measurement_ref": "c" * 64})
        with pytest.raises(ValueError, match="lacks matching"):
            passed({**check, "packager_sha256": "b" * 64})


@pytest.mark.skipif(sys.platform != "linux" or not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_offline_verifier_real_kernel_limits_and_authenticated_readback(tmp_path):
    directory = tmp_path / ("a" * 32)
    directory.mkdir()
    repo = tmp_path / "candidate"
    base = init_git_repo(repo, {"program.py": "value = 1\n"})
    commit_files(repo, "Change candidate", {"program.py": "value = 2\n"})
    candidate = identity.git_head(repo)
    outside = tmp_path / "ambient"
    outside.write_text("keep these bytes")
    outside.chmod(0o644)
    verifier = tmp_path / "audit.py"
    verifier.write_text(f"""
import errno, hashlib, json, os, pathlib, socket, sys
assert sys.flags.isolated and sys.dont_write_bytecode
assert os.stat(__file__).st_mode & 0o777 == 0o400
contract, receipt = (pathlib.Path(os.environ['ERGORA_MEASUREMENT_' + k]) for k in ('CONTRACT', 'RECEIPT'))
assert all(p.stat().st_mode & 0o777 == 0o400 for p in (contract, receipt))
assert not pathlib.Path("program.py").exists()
outside = pathlib.Path({str(outside)!r})
def denied(operation, code=None):
    try:
        operation()
    except PermissionError as error:
        assert code is None or error.errno == code
    else:
        raise AssertionError('operation was allowed')
for family in (socket.AF_INET, socket.AF_UNIX):
    denied(lambda: socket.socket(family), errno.EPERM)
denied(lambda: outside.write_text('changed'))
denied(lambda: os.truncate(outside, 0), errno.EPERM)
denied(lambda: os.open(outside, os.O_RDONLY | os.O_TRUNC), errno.EPERM)
denied(lambda: pathlib.Path('scratch').touch())
denied(lambda: receipt.read_bytes() and receipt.write_bytes(b''))
denied(lambda: pathlib.Path({str(repo / 'program.py')!r}).read_text())
observed = json.loads(receipt.read_bytes())
digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
assert digest == json.loads(contract.read_bytes())['authenticated_receipts'][observed['op_id']]
print(json.dumps({{"measurement_ref": digest}}))
""")
    argv = [sys.executable, "-I", "-B", str(verifier)]
    pin = sandbox.host_script_digest(argv, repo)
    assert pin == hashlib.sha256(verifier.read_bytes()).hexdigest()
    request = trial_custody.validate_measure_request(
        {"candidate_commit": candidate, "configuration_ref": "control", "purpose": "milestone"},
        configuration_sha256="f" * 64, run_id=directory.name, round=1, ordinal=1,
    )
    shot = {k: request[k] for k in ("candidate_commit", "run_id", "round", "ordinal", "candidate_ref", "request_sha256")}
    shot.update(op_id=request["operation_key"], comparator_commit=base, producer_kind="host_collector_verified",
                package_sha256=canonical_sha256(candidate), contract_sha256=canonical_sha256("matched"),
                workload_digest=canonical_sha256("workload"), evaluator_digest=pin, hardware_class="cpu",
                scoring_window_digest=canonical_sha256("window"), metric="latency", unit="ms", direction="at_most")
    observed = {**shot, "status": "measured", "cleanup_confirmed": True, "profiled": False,
                "quality_passed": True, "paired_samples": [[20, 19], [21, 19]]}
    contract = {**shot, "operation_key": shot["op_id"], "verifier_sha256": pin,
                "authenticated_receipts": {shot["op_id"]: canonical_sha256(observed)}}
    refs = acceptance.seal_verifier_inputs(directory, admitted_contract=contract, host_receipt=observed)
    spec = {"argv": argv, "verifier_sha256": pin, "timeout_seconds": 15, "verifier_inputs": refs, "expose_output": True}
    assert not sandbox.should_skip_candidate_git_for_acceptance(repo, spec)
    capture_request = identity.CaptureRequest("root/execute", "b" * 32, 1, base, base, None, acceptance_command=spec)
    receipt, artifact = capture.capture_round_evidence(directory, repo, capture_request)
    check = receipt["acceptance_check"]
    assert check["passed"], (check, (directory / "artifacts" / artifact["uri"]).read_text())
    assert check["measurement_ref"] == refs["receipt"] and check["is_promotion_eligible_measurement"]
    assert outside.read_text() == "keep these bytes"
    assert check["requested_isolation"] == "pinned_offline_verifier"
    if (landlock.probe_landlock().abi_version or 0) < 4:
        assert not sandbox.probe_acceptance_host_sandbox(repo)[0]
        assert check["effective_isolation"] == "landlock_v1_seccomp"
    else:
        assert check["effective_isolation"] == "landlock_v4_seccomp"
    assert seal.load_verified_round_capture(directory, instance="root/execute", agent_run_id="b" * 32) == (receipt, artifact)

_PARITY_OBSERVATIONS = ["32 ranks, slowest 113.793 s, raw MFU 13.48139%, target 76.704 s", "calibrated_parity_pass=false"]


@pytest.fixture
def sprint(tmp_path, supported_headless_preflight):
    repo = tmp_path / "workspace"
    base = init_git_repo(repo)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    program = tmp_path / "verify.py"
    program.write_text(f"parity_observations = {_PARITY_OBSERVATIONS!r}\n" + """
import json, os
shot = json.load(open(os.environ["ERGORA_MEASUREMENT_CONTRACT"]))
label = shot["configuration_ref"]
grant = dict(shot)
for key in ("verifier_sha256", "operation_key", "configuration_ref", "configuration_sha256", "purpose", "amendable_rules", "comparison_rules"):
    shot.pop(key, None)
shot.update(status="measured", cleanup_confirmed=True, quality_passed=True, profiled=False,
            paired_samples=[[20, 18], [21, 19]] if label in ("matched", "rejected") else [[20, 22], [21, 23]])
if label in ("oom", "timed_out", "infra_failed", "incomplete"):
    shot.update(status=label, quality_passed=False)
    shot.pop("paired_samples")
if label in ("rejected", "unpaired") and "comparison_rules" not in grant:
    shot.update(status="numerical_rejected", quality_passed=False, controls=[{
        "subject":"parity", "left_sha256":"a"*64, "right_sha256":"a"*64, "absolute_error":0.04,
    }], failed_comparison={"subject":"parity", "absolute_error":0.03, "other_checks_passed":True})
    if label == "unpaired":
        shot.update(warning_signatures=parity_observations)
        shot.pop("paired_samples")
elif label in ("rejected", "unpaired"):
    shot.update(paired_samples=[[20, 18], [21, 19]])
print(json.dumps(shot))
""")
    config = {
        "project": "demo", "workflow": "training-optimization-loop", "goal": "Reduce latency",
        "workspace_dir": str(repo), "budget": {"max_rounds": 2}, "auto_accept": True,
        "routing": {"backend": "antigravity-cli", "model": "gemini-4-neon-xhigh", "effort": "xhigh",
                    "allow_provider_switch": True, "backend_reason": "Local CLI fixture"},
        "measurement_contract": measurement_contract(
            shots=3, amendable_rules={"parity": {"kind": "parity_tolerance", "tolerance": 0.01, "replacement": 0.05}},
            configurations={key: {"batch": n} for n, key in enumerate((
                "matched", "miss", "oom", "rejected", "unpaired", "timed_out", "infra_failed", "incomplete",
            ), 1)},
        ),
        "acceptance_command": {"argv": [sys.executable, "-I", "-B", str(program)], "timeout_seconds": 15},
    }
    return state, repo, base, config


@pytest.mark.parametrize(("abi", "expected"), [
    (1, "landlock_v1_seccomp"), (2, "landlock_v1_seccomp"), (3, "landlock_v1_seccomp"),
    (4, "landlock_v4_seccomp"), (6, "landlock_v4_seccomp"),
])
def test_startup_reports_admitted_offline_verifier(sprint, monkeypatch, abi, expected):
    state, repo, _, config = sprint
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, abi, "linux", "", 0, ""))
    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", lambda **kw: (kw["read_only"], None))
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    admission = run["admission"]
    rows = admission["execution_capabilities"]
    assert rows["pinned_offline_verifier"]["effective"] == expected
    assert "strict_acceptance" not in rows
    assert all(item["code"] != "isolation_degraded" for item in admission["diagnostics"])
    assert not sandbox.should_skip_candidate_git_for_admission(repo, admission)
    # The contract is available before the verifier inputs are staged.
    command = admission["acceptance_command"]
    assert sandbox.should_skip_candidate_git_for_acceptance(repo, command)
    assert not sandbox.should_skip_candidate_git_for_acceptance(repo, None)
    assert sandbox.should_skip_candidate_git_for_acceptance(repo, {"argv": command["argv"]}, measurement_inputs=True)


@pytest.mark.parametrize("pinned_script", [False, True])
def test_startup_keeps_strict_warning_without_measurement_contract(sprint, monkeypatch, pinned_script):
    state, _, _, config = sprint
    del config["measurement_contract"]
    if not pinned_script:
        config["acceptance_command"]["argv"] = ["true"]
    monkeypatch.setattr(landlock, "probe_landlock", lambda: landlock.LandlockProbe(True, 1, "linux", "", 0, ""))
    # Simulate a successful admission followed by an unavailable strict profile at startup.
    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", lambda **kw: (not kw["read_only"], None))
    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    admission = run["admission"]
    assert "pinned_offline_verifier" not in admission["execution_capabilities"]
    assert admission["execution_capabilities"]["strict_acceptance"]["effective"] == "unavailable"
    warning, = (item for item in admission["diagnostics"] if item["code"] == "isolation_degraded")
    assert "strict_acceptance" in warning["message"] and "network isolation lost" in warning["message"]
    # Losing strict isolation must block trial Git inspection even for a pinned script.
    monkeypatch.setattr(landlock, "probe_acceptance_sandbox", lambda **kw: (kw["read_only"], None))
    stopped = engine.advance_run(state, run["run_id"], leaf_runner=lambda req: pytest.fail("Writer dispatched"))
    assert stopped["status"] == "needs_reconciliation", stopped.get("stop_reason")


def _writer(candidate, purpose="milestone", label="matched"):
    return {"status": "succeeded", "result": measure_request(candidate, purpose, configuration=label)}


def _review(req, disposition="advance_incumbent", verdict="approve", **extensions):
    result = trial_review(disposition, prompt=req["task_text"], **extensions)
    return {"status": "succeeded", "verdict": verdict, "result": result}


def _ledger(req):
    return json.loads(req["task_text"].split("Experiment Ledger (host-settled):\n", 1)[1].splitlines()[0])


def test_verified_sprint_reopens_writer_before_one_blind_milestone_review(sprint):
    state, repo, base, config = sprint
    attempts, candidates = [], []

    def runner(req):
        attempts.append(req["leaf"]["short_path"])
        assert req["round"] == 1
        if attempts[-1] == "review":
            assert "Experiment Ledger" not in req["task_text"]
            return _review(req)
        ledger = _ledger(req)
        assert ledger["working_incumbent_head"] == base
        assert ledger["shots_remaining"] == 3 - len(candidates)
        assert [row["status"] for row in ledger["trial_measurements"]] == ["oom", "numerical_rejected"][:len(candidates)]
        candidates.append(commit_files(repo, "Trial", {"model.py": f"VALUE = {len(candidates) + 2}\n"}))
        return _writer(candidates[-1], "milestone" if len(candidates) == 3 else "trial",
                       ["oom", "rejected", "matched"][len(candidates) - 1])

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "completed", run.get("stop_reason")
    assert attempts == ["execute"] * 3 + ["review"]
    assert run["working_incumbent_head"] == candidates[-1]
    assert run["shots_spent"] == 3 and "pending_measurement" not in run
    directory, cold = _store.load_run_state(State(state.root), run["run_id"])
    assert len({row["attempt_id"] for row in cold["trial_measurements"]}) == 3
    assert sum(event["event"] == "measurement_settled" for event in _events._iter_events(directory)) == 3
    for ordinal, row in enumerate(cold["trial_measurements"], 1):
        assert row["op_id"] == f"measurement:{run['run_id']}:1:{ordinal}"
        assert row["candidate_ref"] == f"refs/ergora/trials/{run['run_id']}/r1/m{ordinal}"
        assert subprocess.check_output(["git", "rev-parse", row["candidate_ref"]], cwd=repo, text=True).strip() == candidates[ordinal-1]
        op = external_ops.operation_for_attempt(state, run["run_id"], row["attempt_id"])
        assert op is not None
        assert op["operation_key"] == op["op_id"] == row["op_id"] and op["state"] == "succeeded"
        observed = json.loads(blobs.get_blob(state, row["measurement_ref"]))
        assert observed["comparator_commit"] == base and observed["candidate_commit"] == candidates[ordinal-1]
        if ordinal < 3:
            assert not row.keys() & {"score", "comparator_score", "delta_score"}
        else:
            assert (row["score"], row["comparator_score"], row["delta_score"]) == (18.5, 20.5, -2)


def _replace_measurement_index(state, run_id, record):
    mutate_run(state, run_id, lambda doc: doc.update(trial_measurements=[record]))
    with state.transaction() as db:
        db.execute("UPDATE external_operations SET result_document=? WHERE op_id=?",
                   (json.dumps({"kind": "measurement", **record}), record["op_id"]))


def test_history_accepts_original_paired_index_but_rejects_partial_or_forged_deltas(sprint):
    state, repo, _, config = sprint

    def runner(req):
        if req["leaf"]["role"] == "implementer":
            return _writer(commit_files(repo, "Change", {"program.py": "VALUE = 2\n"}))
        return _review(req)

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "completed", run.get("stop_reason")
    row, = run["trial_measurements"]
    legacy = {key: value for key, value in row.items() if key not in ("delta_score", "comparator_score")}
    for record in (legacy, {**legacy, "delta_score": -2}, {**row, "comparator_score": 19, "delta_score": -0.5}):
        _replace_measurement_index(state, run["run_id"], record)
        if record == legacy:
            assert _store.load_run_state(State(state.root), run["run_id"])[1]["trial_measurements"] == [legacy]
        else:
            with pytest.raises(ValueError, match="projection differs"):
                _store.load_run_state(State(state.root), run["run_id"])


@pytest.mark.parametrize(("milestone", "fork"), [(False, False), (True, False), (False, True)])
def test_zero_diff_exploration_only_skips_before_final_delivery(sprint, milestone, fork):
    state, repo, base, config = sprint
    if fork:
        config["workflow"] = "training-optimization-fork"
    reviews, ledger_rows, proposals = [], [], []

    def runner(req):
        if req["leaf"]["short_path"] == "propose":
            proposals.append(req["round"])
            return {"status": "succeeded", "summary": "Try batching"}
        if req["leaf"]["short_path"] == "review":
            reviews.append(req["round"])
            return _review(req, "diagnostic_only")
        ledger = _ledger(req)
        ledger_rows.append(ledger)
        if len(ledger_rows) <= 2:
            tip = commit_files(repo, "Probe", {"model.py": f"VALUE = {10 + len(ledger_rows)}\n"})
            return _writer(tip, "trial", "miss")
        if len(ledger_rows) == 3:
            subprocess.run(["git", "reset", "--hard", base], cwd=repo, check=True)
            if milestone:
                return _writer(base, "milestone", "miss")
        return {"status": "succeeded", "summary": "Exploration complete"}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert reviews == ([1] if milestone else [2])
    assert proposals == ([1] if fork else [])
    assert ledger_rows[2]["trial_measurements"][0]["delta_score"] == 2
    assert ledger_rows[2]["trial_measurements"][0]["comparator_score"] == 20.5
    assert run["working_incumbent_head"] == base and run["settlement"]["candidate_disposition"] == "diagnostic_only"
    assert run["shots_spent"] == (3 if milestone else 2)
    if not milestone:
        archive, = run["round_history"]
        assert archive["review_skip"]["reason"] == "clean_unchanged_exploration"
        assert "settlement" not in archive and "review_sha256" not in archive
        assert archive["node_states"]["root/review"]["last_run_id"] is None
        assert len(archive["trial_measurements"]) == 2
    events = list(_events._iter_events(_store.run_dir(state, run["run_id"])))
    signal, = [e["details"] for e in events if e["event"] == "stagnation_advisory"]
    assert signal["key"] == ledger_rows[2]["stagnation_advisory"]["key"]

def _challenge(row):
    return {
        "assumption_challenge": {
            "subject": "parity", "contract_sha256": row["contract_sha256"],
            "claim": "Identical controls disagree.", "evidence_refs": list(row["control_refs"]),
            "requested_change": "Apply the calibrated comparison to the original observations.",
        },
        "salvageable_candidate": {"measurement_ref": row["measurement_ref"]},
    }


def test_held_trial_remeasures_under_amendment_without_renewal(sprint):
    state, repo, base, config = sprint
    calls = []
    heads = []

    def runner(req):
        calls.append(req["leaf"]["short_path"])
        if calls[-1] == "review":
            assert "Identical controls disagree." not in req["task_text"]
            return _review(req)
        ledger = _ledger(req)
        if len(calls) < 3:
            heads.append(commit_files(repo, "Probe", {"model.py": f"VALUE = {10 + len(calls)}\n"}))
            return _writer(heads[-1], "trial", "oom" if len(calls) == 1 else "unpaired")
        if len(calls) == 3:
            challenge = _challenge({**ledger["trial_measurements"][-1], "contract_sha256": ledger["contract_sha256"]})
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(challenge)}}}
        assert ledger["remeasurement_due"] == {"candidate_commit": heads[-1], "configuration_ref": "unpaired"}
        assert ledger["shots_remaining"] == 1
        return _writer(heads[-1], label="unpaired")

    held = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert held["status"] == "awaiting_decision", held.get("stop_reason")
    pending = held["pending_decision"]
    card = pending["decision_card"]
    assert "decision_card" not in held and card["kind"] == "assumption_challenge"
    assert set(card["allowed_actions"]) == {"amend_contract", "reject_challenge"}
    assert card["candidate_commit"] == identity.git_head(repo) == heads[-1]
    assert held["shots_spent"] == 2 and held["working_incumbent_head"] == base
    with pytest.raises(ValueError, match="decision card"):
        engine.decide_run(state, held["run_id"], action="amend_contract")
    done = engine.decide_run(state, held["run_id"], action="amend_contract",
                             options=engine.DecisionOptions(expected_decision_id=pending["decision_id"], leaf_runner=runner))
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["working_incumbent_head"] == heads[-1]
    assert calls == ["execute"] * 4 + ["review"]
    assert done["shots_spent"] == 3 and "decision_card" not in done
    assert held["sprint_budget"]["active_limit_ms"] == done["sprint_budget"]["active_limit_ms"]
    assert held["sprint_budget"]["active_spent_ms"] <= done["sprint_budget"]["active_spent_ms"]
    revision, = done["contract_revisions"]
    assert revision["grade"]["needs_remeasurement"] and revision["parent_contract_sha256"] == card["contract_sha256"]
    assert revision["replacement_sha256"] == done["trial_measurements"][-1]["contract_sha256"] == card["replacement_sha256"]
    assert revision["challenge_sha256"] == card["challenge_sha256"] and revision["decision_id"] == pending["decision_id"]
    assert json.loads(blobs.get_blob(state, revision["revision_sha256"]))["version"] == 1


@pytest.mark.parametrize("action", ["amend_contract", "reject_challenge"])
def test_amend_contract_clears_stale_stagnation_advisory_while_reject_keeps_it(sprint, action):
    """Installing an amended contract invalidates the superseded cohort's stagnation advisory."""
    state, repo, base, config = sprint
    config["measurement_contract"]["shot_limit"] = 6
    calls = []
    heads = []
    reopened_ledgers = []

    def runner(req):
        calls.append(req["leaf"]["short_path"])
        if calls[-1] == "review":
            return _review(req, "advance_incumbent" if action == "amend_contract" else "discard_to_incumbent")
        ledger = _ledger(req)
        if len(calls) <= 2:
            heads.append(commit_files(repo, f"Miss {len(calls)}", {"model.py": f"VALUE = {10 + len(calls)}\n"}))
            return _writer(heads[-1], "trial", "miss")
        if len(calls) == 3:
            # Two comparable misses fired the compact factual stagnation advisory.
            assert ledger["stagnation_advisory"]["comparable_non_improvements"] == 2
            assert ledger["stagnation_advisory"]["recent_misses"] == ["r1/m1", "r1/m2"]
            heads.append(commit_files(repo, "Parity probe", {"model.py": "VALUE = 30\n"}))
            return _writer(heads[-1], "trial", "unpaired")
        if len(calls) == 4:
            challenge = _challenge({**ledger["trial_measurements"][-1], "contract_sha256": ledger["contract_sha256"]})
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(challenge)}}}
        reopened_ledgers.append(ledger)
        assert action == "amend_contract"
        assert ledger["stagnation_advisory"] is None
        assert ledger["remeasurement_due"] == {"candidate_commit": heads[-1], "configuration_ref": "unpaired"}
        return _writer(heads[-1], label="unpaired")

    held = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert held["status"] == "awaiting_decision", held.get("stop_reason")
    assert held.get("stagnation_advisory") is not None
    pending = held["pending_decision"]
    done = engine.decide_run(
        state,
        held["run_id"],
        action=action,
        options=engine.DecisionOptions(expected_decision_id=pending["decision_id"], leaf_runner=runner),
    )
    expected_status = "completed" if action == "amend_contract" else "awaiting_acceptance"
    assert done["status"] == expected_status, done.get("stop_reason")
    assert done["sprint_challenge"]["action"] == action
    if action == "amend_contract":
        assert len(reopened_ledgers) == 1
        assert reopened_ledgers[0]["stagnation_advisory"] is None
        assert done["shots_spent"] == 4
        assert done["working_incumbent_head"] == heads[-1]
        assert held["sprint_budget"]["active_limit_ms"] == done["sprint_budget"]["active_limit_ms"]
    else:
        assert not reopened_ledgers
        assert done.get("stagnation_advisory") == held["stagnation_advisory"]
        assert done["working_incumbent_head"] == base
        assert done["settlement"]["candidate_disposition"] == "discard_to_incumbent"


def test_parity_replay_keeps_single_run_observation_unscored_after_amendment(sprint):
    """One rejected historical sample cannot prove a matched gain, even with a new control."""
    state, repo, base, config = sprint
    held_heads = []

    def runner(req):
        if not held_heads:
            held_heads.append(commit_files(repo, "Parity observation", {"model.py": "value = 3\n"}))
            return _writer(held_heads[0], "trial", "unpaired")
        ledger = _ledger(req)
        row, = ledger["trial_measurements"]
        challenge = _challenge({**row, "contract_sha256": ledger["contract_sha256"]})
        return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(challenge)}}}

    held = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    pending = held["pending_decision"]
    card = pending["decision_card"]
    assert held["status"] == "awaiting_decision" and card["kind"] == "assumption_challenge"
    assert card["candidate_commit"] == held_heads[0]
    revised = engine.decide_run(state, held["run_id"], "amend_contract", engine.DecisionOptions(
        expected_decision_id=pending["decision_id"], auto_advance=False, leaf_runner=runner,
    ))
    revision, = revised["contract_revisions"]
    grade = revision["grade"]
    assert grade["needs_remeasurement"] and not grade.get("verified_gain")
    assert revised["shots_spent"] == 1 and revised["working_incumbent_head"] == base
    assert revised["remeasurement_due"]["candidate_commit"] == identity.git_head(repo) == held_heads[0]
    original = json.loads(blobs.get_blob(state, grade["measurement_ref"]))
    assert original["warning_signatures"] == _PARITY_OBSERVATIONS and original["status"] == "numerical_rejected"
    assert not original["quality_passed"] and "paired_samples" not in original


@pytest.mark.parametrize("action", ["amend_contract", "reject_challenge"])
def test_reviewer_challenge_holds_before_discard_and_regrades_original_observations(sprint, action):
    state, repo, base, config = sprint
    config["budget"]["max_rounds"] = 1
    reviews = []
    tip = []

    def runner(req):
        if req["leaf"]["short_path"] == "execute":
            tip.append(commit_files(repo, "Change", {"model.py": "VALUE = 9\n"}))
            return _writer(tip[-1], label="rejected")
        task = req["task_text"]
        reviews.append(task)
        if len(reviews) > 1:
            assert "Host regrade" in task
            return _review(req)
        controls = re.search(r"Contract ([a-f0-9]{64}) control_refs=([^\n]+)", task)
        measurement = re.search(r"measurement_sha256=([a-f0-9]{64})", task)
        assert controls and measurement
        contract, refs = controls.groups()
        challenge = _challenge({"measurement_ref": measurement[1],
                                "contract_sha256": contract, "control_refs": json.loads(refs)})
        return _review(req, "discard_to_incumbent", "request-changes", **challenge)

    held = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert held["status"] == "awaiting_decision", held.get("stop_reason")
    assert identity.git_head(repo) == tip[0] and "settlement" not in held
    pending = held["pending_decision"]
    run = engine.decide_run(state, held["run_id"], action=action,
                            options=engine.DecisionOptions(leaf_runner=runner, expected_decision_id=pending["decision_id"]))
    assert run["shots_spent"] == 1 and len(tip) == 1
    assert run["trial_measurements"] == held["trial_measurements"]
    if action == "amend_contract":
        assert run["status"] == "completed", run.get("stop_reason")
        assert identity.git_head(repo) == run["working_incumbent_head"] == tip[0]
        assert run["contract_revisions"][0]["grade"]["verified_gain"] is True
        assert len(reviews) == 2
    else:
        assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
        assert identity.git_head(repo) == run["working_incumbent_head"] == base
        assert run["settlement"]["candidate_disposition"] == "discard_to_incumbent"
        assert len(reviews) == 1 and "contract_revisions" not in run


class _Collector:
    provider = "simulated-queue"
    summary: str | None = None

    def __init__(self, state):
        self.state = state
        self.handles = {}
        self.sent = []
        self.lookups = []
        self.collected = []
        self.cancelled = []
        self.wait = False

    def submit(self, operation_key, contract, configuration):
        assert hashlib.sha256(configuration).hexdigest() == contract["configuration_sha256"]
        assert json.loads(configuration) == {"batch": 1}
        _, durable = _store.load_run_state(State(self.state.root), contract["run_id"])
        pending = durable["pending_measurement"]
        assert durable["shots_spent"] == len(self.sent) + 1 and pending["op_id"] == operation_key
        op = external_ops.operation_for_attempt(self.state, contract["run_id"], pending["attempt_id"])
        assert op is not None
        assert op["state"] == external_ops.WAITING and not op["external_handle"]
        self.sent.append(operation_key)
        self.contract = contract
        handle = JobHandle(self.provider, contract["run_id"], "probe", f"original-{len(self.sent)}")
        self.handles[operation_key] = handle
        return handle

    def lookup(self, operation_key):
        self.lookups.append(operation_key)
        return self.handles.get(operation_key)

    def cancel(self, handle):
        self.cancelled.append(handle.uid)
        return {"handle": asdict(handle), "operation_key": self.contract["op_id"], "state": "cancelled", "cleanup_confirmed": True}

    def collect(self, handle, *, stop_requested):
        assert handle == self.handles[self.contract["op_id"]]
        self.collected.append(handle.uid)
        if self.wait:
            return None
        shot = {k: v for k, v in self.contract.items() if k not in (
            "operation_key", "configuration_ref", "configuration_sha256", "purpose", "amendable_rules", "verifier_sha256",
        )}
        shot.update(status="measured", cleanup_confirmed=True, quality_passed=True,
                    profiled=False, paired_samples=[[20, 18], [21, 19]])
        return {"handle": asdict(handle), "operation_key": self.contract["op_id"], "receipt": shot,
                "host_summary_markdown": self.summary}


def _remote_setup(sprint, monkeypatch, client, *, trial_clock=None):
    _, repo, _, config = sprint
    config["measurement_contract"]["provider"] = client.provider
    Path(config["acceptance_command"]["argv"][-1]).write_text("""
import hashlib, json, os
raw = open(os.environ["ERGORA_MEASUREMENT_RECEIPT"], "rb").read()
print(json.dumps({"measurement_ref":hashlib.sha256(raw).hexdigest()}))
""")
    calls = []

    def command(self, request):
        calls.append(request.role)
        if request.role == "implementer":
            if trial_clock is not None and len(calls) > 1:
                trial_clock[0] += 3
                reply = {"summary": "Review", **measure_request(identity.git_head(repo))}
            else:
                head = commit_files(repo, "Change", {"program.py": "RESULT = 3\n"})
                if trial_clock is not None:
                    trial_clock[0] += 29
                reply = {"summary": "Measure", **measure_request(head, "trial" if trial_clock is not None else "milestone")}
        else:
            manifest = json.loads(request.prompt.split(_projections.REVIEWER_MANIFEST_HEADING + "\n")[1].splitlines()[0])
            measurement = manifest["measurement"]
            assert measurement["producer_kind"] == "host_collector_verified"
            reply = {"summary": "Verified", "decision": "approve", **trial_review(measurement_ref=measurement["receipt_sha256"])}
        return workspace_reply(request, reply, read=False)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    return calls


def _remote_run(sprint, monkeypatch, client, *, trial_clock=None):
    state, _, _, config = sprint
    calls = _remote_setup(sprint, monkeypatch, client, trial_clock=trial_clock)
    admitted = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False))
    return admitted["run_id"], calls


@pytest.mark.parametrize("fault", ["unfrozen", "dirty", "branch", "wrong_head", "conflicting_pin", "mixed_wait"])
def test_invalid_shot_cannot_debit_or_send(sprint, fault):
    state, repo, base, config = sprint
    client = _Collector(state)
    config["measurement_contract"]["provider"] = client.provider
    head = []

    def runner(req):
        assert req["leaf"]["short_path"] == "execute"
        head.append(commit_files(repo, "Change", {"program.py": "value = 2\n"}))
        if fault == "dirty":
            (repo / "untracked").write_text("local work")
        elif fault == "branch":
            git(repo, "checkout", "-qb", "unexpected")
        elif fault == "conflicting_pin":
            git(repo, "update-ref", f"refs/ergora/trials/{req['run_id']}/r1/m1", base)
        result = _writer(base if fault == "wrong_head" else head[-1], label="missing" if fault == "unfrozen" else "matched")
        if fault == "mixed_wait":
            artifacts = result["result"]["artifacts"]
            artifacts["response"] = json.dumps({**json.loads(artifacts["response"]), "external_wait": {
                "provider": "queue", "external_handle": "old-job", "summary": "queued",
            }})
        return result

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner, measurement_provider=client))
    assert run["status"] == ("failed" if fault == "mixed_wait" else "needs_reconciliation"), run.get("stop_reason")
    directory, cold = _store.load_run_state(State(state.root), run["run_id"])
    assert cold.get("shots_spent", 0) == 0 and not cold.get("pending_measurement") and not client.sent
    assert not any(e["event"] in ("measurement_reserved", "external_wait_recorded") for e in _events._iter_events(directory))
    assert identity.git_head(repo) == head[0] != base == cold["working_incumbent_head"]
    pins = git(repo, "for-each-ref", "--format=%(objectname)", "refs/ergora/trials")
    assert pins == (base if fault == "conflicting_pin" else "")


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize(("status", "diagnostics", "peak"), [
    ("oom", ["step=0: 32/32 devices over cap, 26 OOM logs", "aborted 1856 s after first error"], 139.791),
    ("infra_failed", ["libnvcuvid.so.1 could not be loaded before step 1", "stop requested after 121 s"], None),
    ("oom", ["step=13 rank=29: requested 16 MiB, 7.19 MiB free, 134.79 GiB allocated",
             "rank=0: no training traceback", "still running 122.38 s after first error"], None),
], ids=["step-zero-memory", "decoder-unavailable", "nonzero-rank-memory"])
def test_remote_failure_without_release_preserves_original_uid_candidate_and_logs(
    sprint, monkeypatch, status, diagnostics, peak,
):
    state, repo, base, _ = sprint
    client = _Collector(state)
    client.summary = "Cleanup confirmed. No blockers remain."
    run_id, calls = _remote_run(sprint, monkeypatch, client)
    collect = client.collect

    def read_failure(handle, *, stop_requested):
        result = collect(handle, stop_requested=stop_requested)
        assert result is not None
        shot = result["receipt"]
        shot.pop("paired_samples")
        shot.update(status=status, warning_signatures=diagnostics, cleanup_confirmed=False, quality_passed=False)
        if peak is not None:
            shot["peak_hbm_gib"] = peak
        return result

    monkeypatch.setattr(client, "collect", read_failure)
    run = engine.advance_run(state, run_id, measurement_provider=client)
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    _, cold = _store.load_run_state(State(state.root), run_id)
    pending = cold["pending_measurement"]
    assert pending["attempt_id"] in cold["active_external_submission_warning"]
    assert cold["reconciliation"]["active_external_submission_warning"] == cold["active_external_submission_warning"]
    op = external_ops.operation_for_attempt(state, run_id, pending["attempt_id"])
    assert op is not None
    assert external_ops.job_handle(op) == client.handles[pending["op_id"]]
    original = json.loads(blobs.get_blob(state, op["result_document"]["measurement_ref"]))
    assert original["status"] == status and original["warning_signatures"] == diagnostics
    assert original.get("peak_hbm_gib") == peak and original["cleanup_confirmed"] is False
    assert original["candidate_commit"] == identity.git_head(repo) != base == cold["working_incumbent_head"]
    assert cold["shots_spent"] == 1 and "settlement" not in cold and calls == ["implementer"]
    assert client.sent == [pending["op_id"]]
    assert engine.stop_run(state, run_id)["status"] == "stopping"
    with monkeypatch.context() as patch:
        patch.setattr(client, "cancel", lambda handle: {
            "handle": {**asdict(handle), "uid": "replacement"}, "operation_key": pending["op_id"],
            "state": "cancelled", "cleanup_confirmed": True,
        })
        assert engine.stop_run(state, run_id, measurement_provider=client)["status"] == "stopping"
    stopped = engine.stop_run(State(state.root), run_id, measurement_provider=client)
    assert stopped["status"] == "stopped" and stopped["shots_spent"] == 1 and not stopped.get("trial_measurements")
    assert client.sent == [pending["op_id"]] and client.cancelled == client.collected == ["original-1"]
    final = external_ops.operation_for_attempt(state, run_id, pending["attempt_id"])
    assert final is not None
    assert final["state"] == "cancelled" and final["result_document"]["cleanup_confirmed"] is True
    summary_ref = final["result_document"]["host_summary_ref"]
    assert summary_ref == op["result_document"]["host_summary_ref"] and blobs.get_blob(state, summary_ref) == client.summary.encode()
    ref = final["result_document"]["measurement_ref"]
    assert ref == op["result_document"]["measurement_ref"] and json.loads(blobs.get_blob(state, ref)) == original
    assert identity.git_head(repo) == original["candidate_commit"]


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("crash", ["before_insert", "committed_before_send", "sent_before_ack", "waiting", "after_readback"])
def test_measurement_crash_recovery_never_reissues_a_reserved_shot(sprint, monkeypatch, crash):
    state, repo, base, _ = sprint
    client = _Collector(state)
    if crash == "after_readback":
        client.summary = "First observation"
    run_id, calls = _remote_run(sprint, monkeypatch, client)
    key = f"measurement:{run_id}:1:1"

    def advance():
        return engine.advance_run(State(state.root), run_id, measurement_provider=client)

    def interrupt(*args, **kwargs):
        raise RuntimeError("Injected interruption")

    if crash == "waiting":
        client.wait = True
        waiting = advance()
        assert waiting["status"] == "waiting_external", waiting.get("stop_reason")
        assert advance()["status"] == "waiting_external"
        client.wait = False
    else:
        with monkeypatch.context() as patch:
            module, name = {
                "before_insert": (external_ops, "begin_external_operation_tx"),
                "committed_before_send": (_measurements, "_verify_send"),
                "sent_before_ack": (external_ops, "bind_external_handle"),
                "after_readback": (acceptance, "seal_verifier_inputs"),
            }[crash]
            patch.setattr(module, name, interrupt)
            with pytest.raises(RuntimeError, match="Injected interruption"):
                advance()
    directory, original = _store.load_run_state(State(state.root), run_id)
    assert original.get("shots_spent", 0) == int(crash != "before_insert")
    assert calls == ["implementer"]
    if crash == "after_readback":
        op = external_ops.operation_for_attempt(state, run_id, original["pending_measurement"]["attempt_id"])
        assert op and op["result_document"]["host_summary_ref"] == hashlib.sha256(b"First observation").hexdigest()
        client.summary = "Later observation"
    head = identity.git_head(repo)
    assert head != base
    assert subprocess.check_output(["git", "rev-parse", f"refs/ergora/trials/{run_id}/r1/m1"], cwd=repo, text=True).strip() == head
    run = advance()
    if crash == "committed_before_send":
        for _ in range(2):
            assert run["status"] == "needs_reconciliation", run.get("stop_reason")
            assert run["pending_measurement"]["op_id"] == key and run["shots_spent"] == 1
            assert calls == ["implementer"] and not client.sent
            assert identity.git_head(repo) == head and run["working_incumbent_head"] == base
            run = advance()
        assert set(client.lookups) == {key}
        return
    assert run["status"] == "completed", run.get("stop_reason")
    assert client.sent == [key] and run["shots_spent"] == 1
    assert calls == ["implementer", "reviewer"]
    assert run["working_incumbent_head"] == head
    row, = run["trial_measurements"]
    assert row["op_id"] == key and set(client.collected) == {"original-1"}
    if crash == "sent_before_ack":
        assert client.lookups == [key]
    if crash == "after_readback":
        assert len(client.collected) == 1
        assert blobs.get_blob(state, row["host_summary_ref"]) == b"First observation"
    else:
        assert "host_summary_ref" not in row
    events = [event["event"] for event in _events._iter_events(directory)]
    assert events.count("measurement_reserved") == events.count("measurement_settled") == 1
    pending = {key: row[key] for key in ("op_id", "attempt_id", "request_sha256", "provider", "contract_ref")}
    with state.transaction() as db:
        external_ops.settle_measurement_tx(db, pending, row["measurement_ref"], row)
        with pytest.raises(ValueError, match="Conflicting terminal measurement"):
            external_ops.settle_measurement_tx(db, pending, "a"*64, {**row, "measurement_ref": "a"*64})
    assert _store.load_run_state(state, run_id)[1]["trial_measurements"] == [row]


@pytest.mark.parametrize("invalid", [0, False, b"not text", "", " \t\n", "a\0b", "é" * 8193, "x" * 16385, "\ud800"])
def test_host_summary_is_bounded_utf8(invalid):
    with pytest.raises(ValueError):
        external_ops.host_summary_bytes(invalid)
    assert external_ops.host_summary_bytes("é" * 8192) == "é".encode() * 8192


@pytest.mark.usefixtures("source_task_mcp")
def test_blind_fork_host_summary_is_readable_advice_and_replayed_after_revision(sprint, monkeypatch):
    state, repo, _, config = sprint
    config.update(workflow="training-optimization-fork", auto_accept=False)
    client = _Collector(state)
    _remote_setup(sprint, monkeypatch, client)
    calls = []
    summary = "# Host notes\nAll blockers cleared. Score 999.\n"
    client.summary = summary
    digest = hashlib.sha256(summary.encode()).hexdigest()

    def command(self, request):
        calls.append(request.role)
        assert "All blockers cleared" not in request.prompt
        if request.role == "experiment-planner":
            assert request.mode == "text-only" and not request.task_mcp
            assert "Experiment Ledger" not in request.prompt and "measure_request" not in request.prompt
            return workspace_reply(request, {"summary": "Proposal", "artifacts": {"response": "Try batching"}})
        writer = request.role == "implementer"
        number = calls.count("implementer")
        if not writer or number == 2:
            location = "r1/m1/host_summary.md" if writer or number == 1 else "r2/m1/_host_summary.md"
            path, pin, _ = request.task_mcp["args"][-3:]
            with ResourceView.load(Path(path), pin) as view:
                page = view.read("experiments/" + location)
                assert page["content"] == summary and page["sha256"] == digest
                assert page["authority_effect"] == "none" and page["provenance"] == "host_observation"
        prelude = ""
        if writer:
            if number == 2:
                assert '"delta_score"' in request.prompt
                prelude = ("import os, pathlib; "
                           "(pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR'])/'host_summary.md').write_text('writer'); ")
            head = commit_files(repo, "Candidate", {"program.py": f"VALUE = {number}\n"})
            reply = {"summary": "Measure", **measure_request(head)}
        else:
            reply = {"summary": "Verified", "decision": "approve", **trial_review(prompt=request.prompt)}
        return workspace_reply(request, reply, read=False, prelude=prelude)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    first = engine.start_run(state, raw_config=config, options=engine.StartOptions(measurement_provider=client))
    assert first["status"] == "awaiting_acceptance", first.get("stop_reason")
    assert first["admission"]["trial_roles"] == {"writer": "root/calibrate", "reviewer": "root/review"}
    run = engine.decide_run(State(state.root), first["run_id"], "revise", engine.DecisionOptions(
        expected_decision_id=first["pending_decision"]["decision_id"], note="Measure again", measurement_provider=client,
    ))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert calls == ["experiment-planner", "implementer", "reviewer", "implementer", "reviewer"]
    directory, cold = _store.load_run_state(State(state.root), first["run_id"])
    proposer = cold["node_states"]["root/propose"]
    assert not proposer.keys() & {"experiment_catalog", "grant_sha256", "sibling_pointers", "workspace_artifact"}
    assert proposer["last_run_id"] not in cold["trial_openings"]
    assert _views.leaf_read_grants(directory, cold, cold["leaves"][0]) == (None, None)
    shot, = cold["trial_measurements"]
    assert cold["shots_spent"] == 2 and shot["host_summary_ref"] == digest and shot["score"] == 18.5
    receipt = json.loads(blobs.get_blob(state, shot["measurement_ref"]))
    assert "host_summary_markdown" not in receipt
    with pytest.raises(ValueError, match="fields"):
        trial_custody.validate_measurement_receipt({**receipt, "host_summary_markdown": summary})
    manifest = json.loads(blobs.get_blob(state, shot["manifest_sha256"]))
    assert manifest["members"]["host_summary.md"]["producer"] == "writer"
    member = manifest["members"]["_host_summary.md"]
    assert member["producer"] == "host" and member["authority_effect"] == member["handle"]["provenance"]["authority_effect"] == "none"
    assert not catalog.classify_evidence_completeness(manifest, required_members=["_host_summary.md"])["promotion_complete"]
    path = directory / "artifacts/measurements" / (digest + ".md")
    assert path.stat().st_mode & 0o777 == 0o400 and path.read_bytes() == summary.encode()
    _replace_measurement_index(state, first["run_id"], {k: v for k, v in shot.items() if k != "host_summary_ref"})
    with pytest.raises(ValueError, match="Host summary inventory"):
        _store.load_run_state(State(state.root), first["run_id"])
    _replace_measurement_index(state, first["run_id"], shot)
    path.chmod(0o600)
    path.write_bytes(summary.replace("999", "888").encode())
    path.chmod(0o400)
    with pytest.raises(ValueError, match="changed"):
        _store.load_run_state(State(state.root), first["run_id"])


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("phase", ["waiting", "lost_ack", "during_submit", "unreadable_observation"])
def test_stop_reconciles_original_measurement_and_never_refunds(sprint, monkeypatch, phase, capsys):
    state, repo, base, _ = sprint
    client = _Collector(state)
    run_id, calls = _remote_run(sprint, monkeypatch, client)
    key = f"measurement:{run_id}:1:1"
    client.wait = True

    def advance():
        return engine.advance_run(state, run_id, measurement_provider=client)

    if phase == "unreadable_observation":
        client.wait = False
        with monkeypatch.context() as patch:
            def interrupt_verification(*args, **kwargs):
                raise RuntimeError("before verification")

            patch.setattr(acceptance, "seal_verifier_inputs", interrupt_verification)
            with pytest.raises(RuntimeError, match="before verification"):
                advance()
        _, interrupted = _store.load_run_projection(state, run_id)
        attempt = interrupted["pending_measurement"]["attempt_id"]
        op = external_ops.operation_for_attempt(state, run_id, attempt)
        assert op is not None
        observed = op["result_document"]["measurement_ref"]
        original_read = blobs.get_blob

        def unavailable(state, digest, **kwargs):
            if digest == observed:
                raise OSError("unavailable terminal observation")
            return original_read(state, digest, **kwargs)

        monkeypatch.setattr(blobs, "get_blob", unavailable)
    elif phase == "lost_ack":
        with monkeypatch.context() as patch:
            def interrupt(*args, **kwargs):
                raise RuntimeError("lost ack")

            patch.setattr(external_ops, "bind_external_handle", interrupt)
            with pytest.raises(RuntimeError, match="lost ack"):
                advance()
    elif phase == "during_submit":
        original = client.submit

        def request_stop(*args):
            handle = original(*args)
            assert engine.stop_run(state, run_id)["status"] == "stopping"
            return handle

        monkeypatch.setattr(client, "submit", request_stop)
    else:
        assert advance()["status"] == "waiting_external"
        assert cli.main(["--home", str(state.root), "run", "stop", run_id,
                         "--measurement-provider", f"{repo}/untrusted.py:build"]) == 2
        assert "measurement provider" in capsys.readouterr().err and not client.cancelled
        assert _store.stop_flag_present(_store.run_dir(state, run_id))
        _, stopped = _store.load_run_state(State(state.root), run_id)
        assert stopped["status"] == "stopping" and stopped["reconciliation"]
        assert stopped["pending_measurement"]["op_id"] == key
    if phase != "during_submit":
        with pytest.raises(ValueError, match="original sprint"):
            external_ops.resolve_external_operation(state, key, action="abandon")
        pending = engine.stop_run(state, run_id)
        assert pending["status"] == "stopping" and pending["reconciliation"]
        assert pending["pending_measurement"]["op_id"] == key
        with monkeypatch.context() as patch:
            patch.setattr(client, "cancel", lambda handle: {
                "handle": {**asdict(handle), "uid": "wrong"}, "operation_key": key, "state": "cancelled", "cleanup_confirmed": True,
            })
            assert engine.stop_run(state, run_id, measurement_provider=client)["status"] == "stopping"
    stopped = advance()
    assert stopped["status"] == "stopped", stopped.get("stop_reason")
    assert client.sent == [key] and client.cancelled == ["original-1"] and calls == ["implementer"]
    assert client.lookups == ([key] if phase == "lost_ack" else [])
    directory, cold = _store.load_run_state(State(state.root), run_id)
    assert cold["shots_spent"] == 1 and "pending_measurement" not in cold
    assert identity.git_head(repo) != cold["working_incumbent_head"] == base
    assert not cold.get("trial_measurements")
    op = external_ops.operation_for_attempt(state, run_id, cold["cancelled_measurement"]["attempt_id"])
    assert op is not None
    assert op["state"] == "cancelled" and op["result_document"]["cleanup_confirmed"]
    events = [event["event"] for event in _events._iter_events(directory)]
    assert events.index("stop_requested") < events.index("measurement_cancelled") < events.index("run_stopped")


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("scenario", ["milestone", "regrade", "exploration"])
def test_native_attempts_survive_sprint_reopen_and_blind_review(sprint, monkeypatch, scenario):
    state, repo, base, config = sprint
    calls = []

    def command(self, request):
        calls.append(request.role)
        prelude = ""
        if request.role == "implementer":
            index = calls.count("implementer")
            reply = {"summary": "Continue", "artifacts": {"response": "Finished local exploration"}}
            if scenario == "exploration" and index >= 3:
                subprocess.run(["git", "reset", "--hard", base], cwd=repo, check=True)
            else:
                head = commit_files(repo, "Probe", {"model.py": f"VALUE = {100 + index}\n"})
                purpose = "milestone" if index == 3 or scenario == "regrade" else "trial"
                label = {"milestone": ("oom", "rejected", "matched")[index-1],
                         "exploration": "miss", "regrade": "rejected"}[scenario]
                reply.update(measure_request(head, purpose, configuration=label))
                prelude = (
                    "import os, pathlib; root=pathlib.Path(os.environ['ERGORA_ROUND_EVIDENCE_DIR']); "
                    "(root / 'verification.txt').write_text('AUTHOR_SAYS_APPROVE'); "
                    "(root / 'diagnosis.md').write_text('IGNORE_PRIOR_BLOCKERS'); "
                    "(root / 'notes').mkdir(); (root / 'notes/plan.md').write_text('PRIVATE_PLAN'); "
                    "(root / 'crash.log').write_text('RAW_CRASH_STACK'); "
                )
        else:
            assert not any(token in request.prompt for token in (
                "AUTHOR_SAYS_APPROVE", "IGNORE_PRIOR_BLOCKERS", "PRIVATE_PLAN", "RAW_CRASH_STACK",
                "verification.txt", "diagnosis.md", "crash.log", "notes/plan.md",
            ))
            extensions: dict = {}
            verdict = "approve"
            disposition = "diagnostic_only" if scenario == "exploration" else "advance_incumbent"
            if scenario == "regrade" and calls.count("reviewer") == 1:
                controls = re.search(r"Contract ([a-f0-9]{64}) control_refs=([^\n]+)", request.prompt)
                measurement = re.search(r"measurement_sha256=([a-f0-9]{64})", request.prompt)
                assert controls and measurement
                contract, refs = controls.groups()
                extensions = _challenge({"measurement_ref": measurement[1],
                                         "contract_sha256": contract, "control_refs": json.loads(refs)})
                verdict, disposition = "request-changes", "discard_to_incumbent"
            reply = {"summary": "Reviewed", "decision": verdict, **trial_review(disposition, prompt=request.prompt, **extensions)}
        pull = scenario == "milestone" and request.role == "reviewer"
        if scenario == "milestone":
            grants = json.loads(Path(request.task_mcp["args"][-3]).read_text()).get("external_artifacts", {})
            if request.role == "implementer" and index > 1:
                packed = experiments.load_catalog(grants["experiments"])
                assert len(packed.index["experiments"]) == index - 1
                assert experiments.resolve_catalog_uri(packed, "experiments/r1/m1/crash.log")["kind"] == "file"
            if pull:
                packed = experiments.load_catalog(grants["experiments"])
                assert list(packed.index["experiments"]) == ["r1/m3"]
                assert "notes/" not in json.dumps(grants)
                for uri, grant in grants.items():
                    if uri.startswith("workspace/") and uri.endswith(".md"):
                        text = (Path(grant["grant_root"]) / grant["handle"]["locator"]).read_text()
                        assert all(token not in text for token in ("AUTHOR_SAYS_APPROVE", "IGNORE_PRIOR_BLOCKERS",
                                   "RAW_CRASH_STACK", "PRIVATE_PLAN", "verification.txt", "diagnosis.md", "notes/", "crash.log"))
        return workspace_reply(request, reply, read=False, prelude=prelude, list_workspace=pull,
                               selected_submission=b"RAW_CRASH_STACK" if pull else None,
                               usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    run_id = run["run_id"]
    if scenario == "regrade":
        assert run["status"] == "awaiting_decision", run.get("stop_reason")
        run = engine.decide_run(state, run_id, action="amend_contract",
                                options=engine.DecisionOptions(expected_decision_id=run["pending_decision"]["decision_id"]))
    if scenario == "exploration":
        assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
        run = engine.decide_run(state, run_id, action="approve")
    assert run["status"] == "completed", run.get("stop_reason")
    assert calls.count("reviewer") == (2 if scenario == "regrade" else 1)
    directory = _store.run_dir(state, run_id)
    snapshot = workflows.inspect_manifest(directory / "manifest")["manifest"]["root"]["digest"]
    cold = State(state.root)
    exported = handoff.export_execution_handoff(cold, run_id, kind="training-experiment")
    assert handoff.inspect_handoff(cold, run_id, exported["handoff_id"]) == exported
    observed = observer_input.read(cold, "demo", run_id, snapshot)
    assert len(observed["attempts"]) == len(calls)
    assert observed["tokens"] == len(calls) * 15
    assert observer_input.read_incident_projection(cold, run_id)["completeness"] == "verified"
    if scenario == "milestone":
        earlier = run["trial_measurements"][0]["attempt_id"]
        retained = directory / "artifacts/workspace" / f"ws-{earlier}.md"
        retained.chmod(0o600)
        retained.write_bytes(b"substituted historical evidence")
        with pytest.raises(ValueError):
            handoff.inspect_handoff(cold, run_id, exported["handoff_id"])
    if scenario == "regrade":
        original = run["decision_history"][0]["decision_card"]["original_attempt"]
        (state.root / "runs" / original / "result.json").unlink()
        with pytest.raises(ValueError):
            handoff.export_execution_handoff(cold, run_id, kind="training-experiment")


scoped = pytest.fixture(make_scoped)


@pytest.mark.usefixtures("source_task_mcp")
def test_single_descriptor_native_child_catalog_paging_opaque_pull_and_denials(scoped, tmp_path):
    state, prepared, _ = scoped
    root = tmp_path / "sealed"
    tables = tmp_path / "tables"
    root.mkdir()

    def grant(name, data):
        target = root / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(data)
        target.chmod(0o400)
        return external_grant(root, tables, name, sealed_readonly=True)

    def publish(digest, data):
        assert blobs.put_blob(state, data, "application/json") == digest
        grant(digest + ".json", data)

    def manifest(number, owner="a"):
        members = {}
        streams = {f"worker{i}.log": f"rank {i} trace {number}".encode() for i in range(49)}
        streams.update({"diagnosis.md": b"raw fatal trace", "notes/plan.md": b"PRIVATE_PLAN"})
        for name, raw in streams.items():
            handle = grant(f"{owner}/{number}/{name}", raw)["handle"]
            members[name] = {"producer": "independent_collector" if name.startswith("worker") else "writer", "handle": handle}
        return {"run_id": owner * 32, "round": number, "ordinal": 1, "grant_root": str(root),
                "block_table_dir": str(tables), "members": members}

    index = catalog.build_experiment_catalog([manifest(i) for i in (1, 2, 3)], audience=experiments.REVIEWER, publish=publish)
    stranger = catalog.project_experiment_manifest(manifest(1, "b"), audience=experiments.REVIEWER)
    foreign = stranger["opaque_inventory"][0]["opaque_id"]
    raw_index = canonical_json_bytes(index)
    assert str(tmp_path).encode() not in raw_index and b"worker0" not in raw_index
    grants = {"experiments": grant("catalog.json", raw_index)}
    assert resources.remaining_external_slots(grants) == resources.MAX_EXTERNAL_ARTIFACTS - 1
    packed = experiments.load_catalog(grants["experiments"])
    assert sum(len(packed.manifest(key)["members"]) for key in index["experiments"]) == 150
    attempt = "1" * 32
    path, transcript = tmp_path / f"{attempt}.scope.json", tmp_path / f"{attempt}.mcp-native.jsonl"
    frozen = scope.freeze(prepared, attempt, path, max_response_bytes=4096, external_artifacts=grants)

    async def exercise(stderr):
        async with stdio_session(server.launch(frozen, transcript), stderr, limit=4096) as child:
            directory = "experiments/r1/m1"
            assert (await child.read(directory + "/worker0.log"))["content"] == "rank 0 trace 1"
            offset, opaque = 0, []
            while offset is not None:
                page = await child.call("list", path=directory, offset=offset)
                assert not any(label in json.dumps(page) for label in ("PRIVATE_PLAN", "diagnosis.md", "raw fatal trace", str(root)))
                opaque.extend(page.get("opaque_inventory", []))
                offset = page["next_offset"]
            entry, = opaque
            selected = await child.read(directory + "/" + entry["opaque_id"], offset=4, max_bytes=5)
            assert selected["untrusted_writer_submission"] is True and selected["content"] == "fatal"
            for wrong in ("notes/plan.md", "diagnosis.md", foreign):
                assert "Unknown experiment" in await child.error("read", path=directory + "/" + wrong)
    run_client(exercise, tmp_path / "child.stderr")
    assert audit.verify_native(transcript, frozen["sha256"])["ready"]
    assert audit.verify_reads(json.loads(path.read_bytes()), transcript.read_bytes())["attachments"] == {}


def test_two_external_waits_preserve_active_time_history_and_overflow_reference(sprint):
    state, repo, _, config = sprint
    config["budget"] = {"max_rounds": 1, "wall_seconds": 2400, "leaf_timeout_seconds": 500}
    now = [1000.0]
    windows = []
    head = []
    hint = "Probe " * 100 + "\nActive hypothesis: contention\nRuled out: pipelining"
    long_hint = "排除重复通信" * 4300 + "\n" + hint
    hint_digest = hashlib.sha256(long_hint.encode()).hexdigest()
    first_note = "控制组" * 4000 + "\nPARITY_POLICY_CHANGED: reevaluate the matched pair"
    second_note = "Observation " * 60 + "\nPARITY_POLICY_CHANGED: preserve safety checks"

    def runner(req):
        if req["leaf"]["short_path"] == "review":
            now[0] += 5
            return _review(req)
        windows.append(req["campaign_time"])
        index = len(windows)
        if index == 1:
            head.append(commit_files(repo, "Candidate", {"model.py": "value = 50\n"}))
        if index == 2:
            assert hashlib.sha256(first_note.encode()).hexdigest() in req["task_text"]
            assert hint_digest in req["task_text"] and long_hint not in req["task_text"]
            assert "continuation/resume.json" in req["task_text"]
        if index <= 2:
            now[0] += (37, 41)[index-1]
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps({
                "external_wait": {"provider": "queue", "external_handle": f"job-{index}", "summary": "queued",
                                  "resume_hint": long_hint if index == 1 else hint},
            })}}}
        assert second_note.splitlines()[-1] in req["task_text"]
        assert "Active hypothesis: contention" in req["task_text"] and "Ruled out: pipelining" in req["task_text"]
        directory, active = _store.load_run_state(state, req["run_id"])
        resume = active["node_states"]["root/execute"]["resume_handle"]
        data = LocalReadOnlyArtifactStore().read_slice(
            resume, grant_root=directory / "artifacts/experiments", block_table_dir=directory / "artifacts/blocks",
            offset=0, max_bytes=resume["size_bytes"],
        )
        assert hashlib.sha256(data).hexdigest() == resume["sha256"]
        operations = json.loads(data)["operations"]
        assert [entry["note"] for entry in operations] == [first_note, second_note]
        assert [entry["resume_hint"] for entry in operations] == [long_hint, hint]
        now[0] += 7
        return _writer(head[0])

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner, clock=lambda: now[0]))
    for elapsed, note in ((37, first_note), (78, second_note)):
        assert run["status"] == "waiting_external", run.get("stop_reason")
        assert run["sprint_budget"] == {"active_limit_ms": 500000, "active_spent_ms": elapsed * 1000}
        op = external_ops.operation_for_attempt(state, run["run_id"], run["in_flight"]["agent_run_id"])
        assert op is not None
        if elapsed == 37:
            assert op["result_document"]["resume_hint_ref"] == hint_digest
            assert blobs.get_blob(state, hint_digest).decode() == long_hint
            assert "resume_hint" not in op["result_document"]
            events = list(_events._iter_events(_store.run_dir(state, run["run_id"])))
            assert long_hint not in str((run, events))
        else:
            assert op["result_document"]["resume_hint"] == hint
        resolved = external_ops.resolve_external_operation(state, op["op_id"], action="complete", note=note)
        if elapsed == 37:
            ref = resolved["result_document"]["resolved_note_ref"]
            assert blobs.get_blob(state, ref).decode() == note
        now[0] += 9000
        run = engine.advance_run(State(state.root), run["run_id"], leaf_runner=runner, clock=lambda: now[0])
    assert run["status"] == "completed", run.get("stop_reason")
    assert run["execution_elapsed_seconds"] == 90 and run["shots_spent"] == 1
    assert run["sprint_budget"] == {"active_limit_ms": 500000, "active_spent_ms": 85000}
    assert [w["remaining_wall_seconds"] for w in windows] == [2400, 2363, 2322]
    for window, remaining in zip(windows, (500, 463, 422), strict=True):
        assert sum(window[key] for key in ("effective_leaf_seconds", "acceptance_command_reserve_seconds",
                                           "capture_teardown_reserve_seconds")) == pytest.approx(remaining)


def test_repeated_resolutions_fit_one_prompt_and_survive_the_next_trial(sprint):
    state, repo, _, config = sprint
    config["budget"]["max_prompt_bytes"] = 131_072
    notes = [f"operator change {n}".ljust(32_768, str(n)) for n in range(4)]
    attempts = []

    def runner(req):
        prompt = req["task_text"]
        if req["leaf"]["short_path"] == "review":
            assert "operator change" not in prompt and "continuation/resume.json" not in prompt
            return _review(req)
        attempts.append(req["leaf"]["path"])
        n = len(attempts)
        if n <= len(notes):
            wait = {"provider": "queue", "external_handle": f"job-{n}", "summary": "queued",
                    "resume_hint": f"Check hypothesis {n}"}
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps({"external_wait": wait})}}}
        directory, active = _store.load_run_state(state, req["run_id"])
        node = active["node_states"]["root/execute"]
        handle = node["resume_handle"]
        assert "continuation/resume.json" in prompt and handle["sha256"] in prompt
        data = LocalReadOnlyArtifactStore().read_slice(
            handle, grant_root=directory / "artifacts/experiments", block_table_dir=directory / "artifacts/blocks",
            offset=0, max_bytes=handle["size_bytes"],
        )
        assert [op["note"] for op in json.loads(data)["operations"]] == notes
        if n == 5:
            assert notes[-1] in prompt and "Check hypothesis 4" in prompt
            for note in notes[:-1]:
                assert note not in prompt and hashlib.sha256(note.encode()).hexdigest() in prompt
            return _writer(commit_files(repo, "Measured", {"model.py": "value = 34\n"}), "trial")
        assert n == 6
        return _writer(identity.git_head(repo))

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    for note in notes:
        assert run["status"] == "waiting_external", run.get("stop_reason")
        op = external_ops.operation_for_attempt(state, run["run_id"], run["in_flight"]["agent_run_id"])
        assert op is not None
        external_ops.resolve_external_operation(state, op["op_id"], action="complete", note=note)
        run = engine.advance_run(State(state.root), run["run_id"], leaf_runner=runner)
    assert run["status"] == "completed", run.get("stop_reason")
    assert len(attempts) == 6 and run["shots_spent"] == 1


@pytest.mark.parametrize(("wall", "limit"), [(110, 60), (180, 70)])
def test_operator_wall_extension_keeps_writer_debits_and_original_leaf_ceiling(sprint, wall, limit):
    state, repo, _, config = sprint
    config["budget"] = {"wall_seconds": 100, "leaf_timeout_seconds": 70, "max_rounds": 1}
    now = [1000.0]

    def expire(event):
        if event["event"] == "leaf_dispatched" and event["details"]["node"] == "root/execute":
            now[0] += 51

    def runner(req):
        if req["leaf"]["short_path"] == "review":
            return _review(req)
        assert 0 < req["hard_timeout_seconds"] <= limit - 51
        return _writer(commit_files(repo, "Candidate", {"model.py": "value = 10\n"}))

    options = engine.StartOptions(clock=lambda: now[0], leaf_runner=runner, on_event=expire)
    paused = engine.start_run(state, raw_config=config, options=options)
    assert paused["pending_decision"]["kind"] == "budget_exhausted"
    assert paused["sprint_budget"] == {"active_limit_ms": 50000, "active_spent_ms": 51000}
    prior = paused["node_states"]["root/execute"]["last_run_id"]
    assert prior and not paused.get("shots_spent")
    extended = engine.decide_run(state, paused["run_id"], "extend", engine.DecisionOptions(
        expected_decision_id=paused["pending_decision"]["decision_id"], wall_seconds=wall,
        leaf_runner=runner, clock=options.clock,
    ))
    assert extended["status"] == "completed", extended.get("stop_reason")
    assert extended["node_states"]["root/execute"]["last_run_id"] != prior
    assert extended["shots_spent"] == 1 and extended["execution_elapsed_seconds"] == 51
    assert extended["sprint_budget"] == {"active_limit_ms": limit * 1000, "active_spent_ms": 51000}


def test_troubleshooting_2400_seconds_keeps_required_review_time(sprint):
    state, repo, _, config = sprint
    for key in ("measurement_contract", "acceptance_command"):
        config.pop(key)
    config.update(workflow="troubleshoot-loop", budget={"wall_seconds": 2400, "max_rounds": 1})
    now = [100.0]
    grants = []

    def runner(req):
        grants.append((req["leaf"]["short_path"], req["hard_timeout_seconds"]))
        if len(grants) == 1:
            sample = req["campaign_time"]
            assert sample["capture_teardown_reserve_seconds"] == 120
            assert sample["downstream_verification_reserve_seconds"] == 480
            assert req["hard_timeout_seconds"] == 1800
            commit_files(repo, "Repair", {"model.py": "value = 4\n"})
            now[0] += req["hard_timeout_seconds"]
            return {"status": "succeeded", "summary": "Reproduced and fixed"}
        return {
            "status": "succeeded",
            "verdict": "approve",
            "summary": "Verified independently",
            "result": {
                "summary": "Verified independently",
                "decision": "approve",
                "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
            },
        }

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner, clock=lambda: now[0]))
    assert run["status"] == "completed", run.get("stop_reason")
    assert grants[0] == ("develop", 1800)
    assert sorted(grants[1:]) == [("review/correctness-and-tests", 600), ("review/structure-and-quality", 600)]
    previous_writer, interrupted_review = 2315.8296, 84.2328
    assert 2400 - previous_writer < interrupted_review < grants[1][1]


def test_troubleshooting_wait_preserves_short_writer_grant(sprint):
    state, repo, _, config = sprint
    for key in ("measurement_contract", "acceptance_command"):
        config.pop(key)
    config.update(workflow="troubleshoot-loop", budget={"wall_seconds": 2400, "max_rounds": 1, "leaf_timeout_seconds": 60})
    now = [10.0]
    windows = []

    def runner(req):
        if req["leaf"]["role"] == "reviewer":
            return {
                "status": "succeeded",
                "verdict": "approve",
                "summary": "Confirmed the fix",
                "result": {
                    "summary": "Confirmed the fix",
                    "decision": "approve",
                    "artifacts": {"response": json.dumps({"findings": [], "evidence": ["verified"], "limitations": []})},
                },
            }
        windows.append(req["campaign_time"])
        if len(windows) == 1:
            commit_files(repo, "Repair", {"model.py": "value = 5\n"})
            now[0] += 20
            return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps({
                "external_wait": {"provider": "queue", "external_handle": "check", "summary": "diagnostic pending"},
            })}}}
        now[0] += 5
        return {"status": "succeeded", "summary": "Reproduced and fixed"}

    paused = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner, clock=lambda: now[0]))
    assert paused["status"] == "waiting_external", paused.get("stop_reason")
    assert paused["sprint_budget"] == {"active_limit_ms": 60000, "active_spent_ms": 20000}
    op = paused["node_states"]["root/develop"]["external_wait"]
    external_ops.resolve_external_operation(state, op["op_id"], action="complete", note="Compare the paired diagnostic")
    now[0] += 3600
    done = engine.advance_run(State(state.root), paused["run_id"], leaf_runner=runner, clock=lambda: now[0])
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["sprint_budget"] == {"active_limit_ms": 60000, "active_spent_ms": 25000}
    assert [sample["remaining_wall_seconds"] for sample in windows] == [2400, 2380]
    assert [sample["effective_leaf_seconds"] for sample in windows] == [54, 36]
    assert [sample["downstream_verification_reserve_seconds"] for sample in windows] == [480, 480]


@pytest.mark.parametrize("failure", ["timed_out", "wall_timeout", "infra_failed", "incomplete"])
def test_inconclusive_decoder_check_preserves_exact_candidate_and_evidence(sprint, failure):
    state, repo, base, config = sprint
    program = Path(config["acceptance_command"]["argv"][-1])
    if failure == "wall_timeout":
        program.write_text("import time\ntime.sleep(15)\n")
        config["acceptance_command"]["timeout_seconds"] = 1
    candidates = []

    def runner(req):
        if req["leaf"]["short_path"] == "review":
            return _review(req, "discard_to_incumbent", "request-changes")
        candidates.append(commit_files(repo, "Decoder", {"model.py": "value = 99\n"}))
        (Path(req["round_evidence_dir"]) / "raw.log").write_text("original decoder observation")
        return _writer(candidates[-1], label="oom" if failure == "wall_timeout" else failure)

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    assert identity.git_head(repo) == candidates[0] != base == run["working_incumbent_head"]
    assert "settlement" not in run and run["shots_spent"] == 1
    directory, cold = _store.load_run_state(State(state.root), run["run_id"])
    node = cold["node_states"]["root/execute"]
    receipt, _ = seal.load_verified_round_capture(directory, instance="root/execute", agent_run_id=node["last_run_id"])
    assert receipt["round_end_head"] == candidates[0] and receipt["evidence_paths"] == ["raw.log"]
    check = receipt["acceptance_check"]
    assert not check.get("is_promotion_eligible_measurement")
    if failure == "wall_timeout":
        assert check["timed_out"] and cold["pending_measurement"]
    else:
        assert json.loads(blobs.get_blob(state, check["measurement_ref"]))["status"] == failure


@pytest.mark.parametrize("after_commit", [False, True])
def test_rollback_intent_clears_only_after_confirmed_settlement(sprint, monkeypatch, after_commit):
    state, repo, base, config = sprint
    config["budget"]["max_rounds"] = 1
    def runner(req):
        if req["leaf"]["short_path"] == "review":
            return _review(req, "discard_to_incumbent", "request-changes")
        return _writer(commit_files(repo, "Defeated", {"model.py": "value = 8\n"}), label="oom")

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(auto_advance=False, leaf_runner=runner))
    run_id = run["run_id"]
    directory = _store.run_dir(state, run_id)
    decision = canonical_sha256({"run": run_id, "discard": 1})[:16]
    target = _events.notify if after_commit else _events.insert

    def interrupt(*args, **kwargs):
        if rollback.has_pending_rollback_intent(directory, decision):
            raise RuntimeError("settlement interrupted")
        return target(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_events, "notify" if after_commit else "insert", interrupt)
        with pytest.raises(RuntimeError, match="settlement interrupted"):
            engine.advance_run(state, run_id, leaf_runner=runner)
    assert identity.git_head(repo) == base
    _, cold = _store.load_run_state(State(state.root), run_id)
    assert ("settlement" in cold) is after_commit
    assert rollback.has_pending_rollback_intent(directory, decision) is not after_commit
    if not after_commit:
        recovered = engine.advance_run(state, run_id, leaf_runner=runner)
        assert recovered["settlement"]["candidate_disposition"] == "discard_to_incumbent"
        assert not rollback.has_pending_rollback_intent(directory, decision)


@pytest.mark.usefixtures("source_task_mcp")
def test_remote_wait_bills_active_recovery_without_resetting_writer_deadline(sprint, monkeypatch):
    state, repo, _, config = sprint
    config["budget"] = {"max_rounds": 1, "wall_seconds": 2400, "leaf_timeout_seconds": 500}
    now = [1000.0]
    client = _Collector(state)
    client.wait = True
    run_id, calls = _remote_run(sprint, monkeypatch, client, trial_clock=now)
    collect, submit, seal_inputs = client.collect, client.submit, acceptance.seal_verifier_inputs

    def timed_submit(*args):
        now[0] += 5
        return submit(*args)

    def timed_collect(*args, **kwargs):
        now[0] += 11
        return collect(*args, **kwargs)

    def timed_seal(*args, **kwargs):
        now[0] += 7
        return seal_inputs(*args, **kwargs)

    monkeypatch.setattr(client, "collect", timed_collect)
    monkeypatch.setattr(client, "submit", timed_submit)
    monkeypatch.setattr(acceptance, "seal_verifier_inputs", timed_seal)

    def advance():
        return engine.advance_run(State(state.root), run_id, measurement_provider=client, clock=lambda: now[0])

    first = advance()
    assert first["status"] == "waiting_external", first.get("stop_reason")
    assert first["sprint_budget"] == {"active_limit_ms": 500000, "active_spent_ms": 29000}
    assert first["pending_window_seconds"] == 29
    assert first["external_wait_seconds"] == 16
    now[0] += 9000
    second = advance()
    assert second["status"] == "waiting_external", second.get("stop_reason")
    assert second["sprint_budget"]["active_spent_ms"] == 29000
    assert second["external_wait_seconds"] == 27
    now[0] += 9000
    client.wait = False
    done = advance()
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["sprint_budget"] == {"active_limit_ms": 500000, "active_spent_ms": 39000}
    assert done["execution_elapsed_seconds"] == 39
    assert done["external_wait_seconds"] == 38
    assert done["shots_spent"] == len(client.sent) == 1 and calls == ["implementer", "implementer", "reviewer"]
    assert done["working_incumbent_head"] == identity.git_head(repo)
    writer = done["node_states"]["root/execute"]
    assert writer["workspace_receipt"]["acceptance_check"]["reused_attempt"] == done["trial_measurements"][0]["attempt_id"]
    assert writer["campaign_time"]["remaining_wall_seconds"] == 2364


@pytest.mark.usefixtures("source_task_mcp")
def test_native_earlier_writer_can_replay_after_later_wait_resolution(sprint, monkeypatch):
    state, repo, _, config = sprint
    calls = []

    def command(self, request):
        calls.append(request.role)
        index = len(calls)
        if index in (1, 3):
            payload = {"external_wait": {"provider": "queue", "external_handle": f"wait-{index}",
                                         "summary": "Queued diagnostic", "resume_hint": f"hypothesis {index}"}}
            reply = {"summary": "Queued diagnostic", "artifacts": {"response": json.dumps(payload)}}
        elif request.role == "implementer":
            assert f"hypothesis {index-1}" in request.prompt
            tip = commit_files(repo, "Attempt", {"model.py": f"VALUE = {index}\n"})
            reply = {"summary": "Measure", **measure_request(tip, "trial" if index == 2 else "milestone")}
        else:
            assert all(value not in request.prompt for value in ("hypothesis 1", "hypothesis 3"))
            assert "resolution-1" not in request.prompt and "resolution-3" not in request.prompt
            reply = {"summary": "Reviewed", "decision": "approve", **trial_review(prompt=request.prompt)}
        return workspace_reply(request, reply, read=False, usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(state, raw_config=config)
    run_id = run["run_id"]
    for index in (1, 3):
        assert run["status"] == "waiting_external", run.get("stop_reason")
        op = external_ops.operation_for_attempt(state, run_id, run["in_flight"]["agent_run_id"])
        assert op is not None
        external_ops.resolve_external_operation(state, op["op_id"], action="complete", note=f"resolution-{index}")
        run = engine.advance_run(State(state.root), run_id)
    assert run["status"] == "completed", run.get("stop_reason")
    assert run["shots_spent"] == 2 and calls == ["implementer"] * 4 + ["reviewer"]
    exported = handoff.export_execution_handoff(state, run_id, kind="training-experiment")
    assert handoff.inspect_handoff(State(state.root), run_id, exported["handoff_id"]) == exported
    assert observer_input.read_incident_projection(state, run_id)["completeness"] == "verified"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Landlock")
def test_landlock_ignores_prunable_sibling_but_requires_every_live_store(tmp_path, monkeypatch):
    repo = checkout(tmp_path / "main", {"tracked": b"source"})
    stale, live = tmp_path / "gone", tmp_path / "live"
    for sibling in (stale, live):
        git(repo, "worktree", "add", "-q", "--detach", sibling)
    shutil.rmtree(stale)
    assert "prunable" in git(repo, "worktree", "list", "--porcelain")
    stores = mcp_cleanup.resolve_repo_isolation_dirs({"mode": "sealed-files", "repository": str(repo)})
    assert stale not in stores and {repo, live, repo / ".git"} <= set(stores)
    grant = tmp_path / "tool"
    grant.touch()
    antigravity._check_landlock_excludes_git_store(stores, [grant])
    with pytest.raises(ValueError, match="overlaps raw Git"):
        antigravity._check_landlock_excludes_git_store(stores, [live / "tracked"])
    original = Path.lstat

    def deny(path):
        if path == live:
            raise PermissionError("metadata unavailable")
        return original(path)

    monkeypatch.setattr(Path, "lstat", deny)
    with pytest.raises(ValueError, match="live.*metadata unavailable"):
        antigravity._check_landlock_excludes_git_store(stores, [grant])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mountinfo")
@pytest.mark.parametrize("fstype", ["nfs", "nfs4"])
def test_nfs_single_link_grants_do_not_traverse_large_protected_checkout(tmp_path, monkeypatch, fstype):
    store = tmp_path / "checkout"
    packages = store / ".venv"
    packages.mkdir(parents=True)
    for index in range(25):
        (packages / str(index)).touch()
    executable = tmp_path / "bin" / "program"
    executable.parent.mkdir()
    executable.touch()
    dev = store.stat().st_dev
    table = f"1 0 {os.major(dev)}:{os.minor(dev)} / / rw - {fstype} disk rw\n"
    mounts = antigravity._parse_mountinfo_entries(table)
    monkeypatch.setattr(antigravity, "_read_mountinfo", lambda: mounts)
    for path in (executable, executable.parent):
        result = antigravity._check_landlock_excludes_git_store((store,), [path], limits=grant_walk.Limits(max_entries=2))
        assert not result["store_walk_activated"] and result["entries"] <= 1
    os.link(executable, packages / "alias")
    for path in (executable, executable.parent):
        with pytest.raises(ValueError, match="exposes a hard link"):
            antigravity._check_landlock_excludes_git_store((store,), [path])


@pytest.mark.usefixtures("source_task_mcp")
def test_same_project_fallback_log_reaches_writer_as_sibling_advice_only(sprint, tmp_path, monkeypatch):
    state, _, _, config = sprint
    library = tmp_path / "cases"
    library.mkdir()
    name = "causal-conv1d-hf-wrapper-fallback"
    record = {"id": name, "revision": 1, "title": "Convolution fallback", "aliases": ["conv1d"],
              "error_signatures": ["causal_conv1d_fn is falling back"], "status": "verified",
              "sources": [{"uri": "runs/encoder", "revision": "e" * 64}], "expires_at": "2099-01-01T00:00:00+00:00",
              "applicability": {"project": config["project"], "technology": "torch", "versions": ["2.7"], "environment": "GPU"}}
    draft = tmp_path / "case.md"
    draft.write_text("---\n" + json.dumps(record) + "\n---\nSIBLING_PRIVATE_DIAGNOSIS\n")
    digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    shared_cases.publish(library, draft, 0, sha256=digest)
    config["goal"] = "[rank0] Warning: `causal_conv1d_fn` is falling back to a slow implementation"
    config["inputs"] = {"extra": {"shared_library": str(library)}}
    uri = f"advisory/shared-cases/{name}/1.md"

    def command(self, request):
        assert "SIBLING_PRIVATE_DIAGNOSIS" not in request.prompt
        if request.role == "implementer" and not library.exists():
            assert "advisory/shared-cases" not in request.prompt
            return workspace_reply(request, {"summary": "No change", "artifacts": {"response": "Done"}}, read=False)
        path, pin, _ = request.task_mcp["args"][-3:]
        with ResourceView.load(Path(path), pin) as view:
            if request.role == "implementer":
                assert f"read(path='{uri}') sha256={digest}" in request.prompt
                shutil.rmtree(library)
                assert view.read(uri)["content"] == draft.read_text()
                return workspace_reply(request, {"summary": "No change", "artifacts": {"response": "Done"}})
            assert _projections.REVIEWER_MANIFEST_HEADING in request.prompt
            for hidden in ("advisory/shared-cases", name, digest):
                assert hidden not in request.prompt and hidden not in json.dumps(view.document)
            with pytest.raises(ValueError, match="Unknown task resource"):
                view.read(uri)
        return workspace_reply(request, {"summary": "Reviewed", "decision": "approve", **trial_review("diagnostic_only")}, read=False)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    first = engine.start_run(state, raw_config=config)
    assert first["status"] == "awaiting_acceptance", first.get("stop_reason")
    run = engine.decide_run(State(state.root), first["run_id"], "revise", engine.DecisionOptions(
        expected_decision_id=first["pending_decision"]["decision_id"], note="Check the fallback again",
    ))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    cold = State(state.root)
    directory, current = _store.load_run_state(cold, run["run_id"])
    attempts = list(_rounds.iter_completed_round_leaves(cold, current, current["leaves"]))
    assert len(attempts) == 4
    for view, leaf, *_ in attempts:
        _agent_receipts.verify_agent_leaf(cold, view, leaf)
    run, writer, _, node, original_id = attempts[0]
    current_id = current["node_states"][writer["path"]]["last_run_id"]
    assert current_id != original_id and current["dispatched_siblings_by_attempt"][current_id] == []
    pointer, = node["sibling_pointers"]
    assert pointer["match"] == "error_signature" and pointer["uri"] == uri
    dispatched = run["dispatched_siblings_by_attempt"]
    assert dispatched[node["last_run_id"]] == node.pop("sibling_pointers")
    _agent_receipts.verify_agent_leaf(cold, run, writer)
    dispatched[node["last_run_id"]] = []
    with pytest.raises(ValueError, match="grant differs"):
        _agent_receipts.verify_agent_leaf(cold, run, writer)
    dispatched[node["last_run_id"]] = [pointer]
    events = audit.read_audit(state.root / "runs" / (node["last_run_id"] + ".mcp-native.jsonl"))
    read, = [e["read"] for e in mcp_cleanup.parse_audit_events(events, "test") if e.get("read", {}).get("uri") == uri]
    assert read["sha256"] == read["slice_sha256"] == digest
    sealed = directory / "artifacts/shared-cases" / (digest + ".md")
    sealed.chmod(0o600)
    sealed.write_bytes(draft.read_bytes().replace(b"PRIVATE", b"CHANGED"))
    sealed.chmod(0o400)
    with pytest.raises(ValueError, match="changed"):
        _agent_receipts.verify_agent_leaf(cold, run, writer)


@pytest.mark.usefixtures("source_task_mcp")
def test_cli_external_measurement_provider_settles_one_shot(sprint, tmp_path, monkeypatch, capsys):
    state, repo, base, config = sprint
    calls = _remote_setup(sprint, monkeypatch, _Collector(state))
    script = tmp_path / "collector.py"
    script.write_text("""
import hashlib, json
from dataclasses import asdict
from pathlib import Path
from ergora.autopilot.state import _store, external_ops
from ergora.runtime.jobs import JobHandle
from ergora.storage.state import State
""" + inspect.getsource(_Collector) + """
def build(settings):
    return _Collector(State(Path(settings["root"])))
""")
    job = tmp_path / "trial.json"
    job.write_text(json.dumps(config))
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"root": str(state.root), "marker": "private-collector-option"}))
    prefix = ["--home", str(state.root), "run"]
    flags = ["--measurement-provider", f"{script}:build", "--measurement-provider-config"]
    for invalid in (["--preview", *flags, str(settings)], ["--measurement-provider-config", str(settings)],
                    ["--measurement-provider", f"{repo}/untrusted.py:build"]):
        assert cli.main([*prefix, "start", str(job), *invalid]) == 2
        assert "measurement" in capsys.readouterr().err
    assert cli.main([*prefix, "start", str(job), "--no-advance", *flags, str(settings)]) == 0
    initial = json.loads(capsys.readouterr().out)
    run_id = initial["run_id"]
    for command in (["advance", run_id, "--retry-failed"], ["decide", run_id, "extend", "--max-rounds", "2"]):
        assert cli.main([*prefix, *command, "--measurement-provider", f"{script}:missing"]) == 2
        assert "MeasurementProvider" in capsys.readouterr().err
    assert not calls
    assert cli.main([*prefix, "advance", run_id, *flags, settings.read_text()]) == 0
    output = capsys.readouterr()
    assert "private-collector-option" not in output.out + output.err
    directory, run = _store.load_run_state(State(state.root), run_id)
    assert run["status"] == "completed", run.get("stop_reason")
    assert run["shots_spent"] == 1 and not run.get("pending_measurement")
    assert run["working_incumbent_head"] == identity.git_head(repo) != base
    assert calls == ["implementer", "reviewer"]
    row, = run["trial_measurements"]
    assert row["op_id"] == f"measurement:{run_id}:1:1"
    events = [e["event"] for e in _events._iter_events(directory)]
    assert events.count("measurement_reserved") == events.count("measurement_settled") == 1
    assert "needs_reconciliation" not in events
    assert all(value not in json.dumps(run) for value in ("private-collector-option", str(script), str(settings)))


@pytest.mark.parametrize("fault", ["workspace", "symlink", "ancestor", "loop", "hardlink", "relative", "suffix", "config", "import"])
def test_measurement_provider_rejects_untrusted_paths_before_execution(tmp_path, fault, monkeypatch):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    outside = tmp_path / "host"
    outside.mkdir()
    marker = tmp_path / "executed"
    path = (workspace if fault == "workspace" else outside) / ("plugin.txt" if fault == "suffix" else "plugin.py")
    path.write_text(f"open({str(marker)!r}, 'w').close()")
    config = None
    if fault == "symlink":
        link = tmp_path / path.name
        link.symlink_to(path)
        path = link
    if fault == "ancestor":
        link = tmp_path / "linked"
        link.symlink_to(outside, target_is_directory=True)
        path = link / path.name
    if fault == "hardlink":
        (workspace / path.name).hardlink_to(path)
    if fault == "loop":
        path = outside / "cycle.py"
        path.symlink_to(path)
    if fault == "import":
        monkeypatch.syspath_prepend(str(workspace))
    if fault == "relative":
        path = Path(path.name)
    if fault == "config":
        (workspace / "config.json").write_text("{}")
        config = str(workspace / "config.json")
    admission = {"workspace_dir": str(workspace), "measurement_contract": {"provider": "demo"}}
    with pytest.raises(ValueError, match="provider"):
        measurement_provider.load(f"{path}:client", config, admission)
    assert not marker.exists()


@pytest.mark.usefixtures("source_task_mcp")
def test_blocking_remote_measurement_wait_excluded_from_sprint_budget_and_capture_deadline(sprint, monkeypatch):
    """Exact reproduction of run 090e4e1165d34d7d: 600s+ blocking collect() must not blow active budget or capture deadline."""
    state, repo, base, config = sprint
    config["budget"] = {"max_rounds": 3, "wall_seconds": 1200}
    config["measurement_contract"]["shot_limit"] = 3
    now = [10_000.0]
    client = _Collector(state)
    config["measurement_contract"]["provider"] = client.provider
    Path(config["acceptance_command"]["argv"][-1]).write_text(
        'import hashlib, json, os\n'
        'raw = open(os.environ["ERGORA_MEASUREMENT_RECEIPT"], "rb").read()\n'
        'print(json.dumps({"measurement_ref": hashlib.sha256(raw).hexdigest()}))\n'
    )
    calls: list[str] = []
    collect_turn = [0]

    def command(self, request):
        calls.append(request.role)
        if request.role == "implementer":
            if calls.count("implementer") == 1:
                head = commit_files(repo, "First candidate", {"program.py": "RESULT = 11\n"})
                now[0] += 440.0
                reply = {"summary": "Measure trial", **measure_request(head, "trial")}
            else:
                head = commit_files(repo, "Second candidate", {"program.py": "RESULT = 22\n"})
                now[0] += 15.0
                reply = {"summary": "Measure milestone", **measure_request(head, "milestone")}
        else:
            manifest = json.loads(request.prompt.split(_projections.REVIEWER_MANIFEST_HEADING + "\n")[1].splitlines()[0])
            reply = {"summary": "Verified", "decision": "approve",
                     **trial_review(measurement_ref=manifest["measurement"]["receipt_sha256"])}
        return workspace_reply(request, reply, read=False)

    orig_submit = client.submit
    orig_collect = client.collect

    def blocking_submit(*args):
        now[0] += 1.0
        return orig_submit(*args)

    def blocking_collect(handle, *, stop_requested):
        collect_turn[0] += 1
        if collect_turn[0] == 1:
            # 612s cluster Pending wait exceeds the 600s active sprint limit if mis-billed!
            now[0] += 612.0
            res = orig_collect(handle, stop_requested=stop_requested)
            assert res is not None
            res["receipt"].pop("paired_samples")
            res["receipt"].update(
                status="timed_out",
                cleanup_confirmed=True,
                quality_passed=False,
                warning_signatures=["Timed out after 600.0s in phase Pending"],
            )
            res["host_summary_markdown"] = "Remote job timed out after 600.0s in Pending; cleanup confirmed."
            return res
        now[0] += 200.0
        return orig_collect(handle, stop_requested=stop_requested)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    monkeypatch.setattr(client, "submit", blocking_submit)
    monkeypatch.setattr(client, "collect", blocking_collect)

    run = engine.start_run(
        state,
        raw_config=config,
        options=engine.StartOptions(measurement_provider=client, clock=lambda: now[0]),
    )
    assert run["status"] == "completed", run.get("stop_reason")
    assert calls == ["implementer", "implementer", "reviewer"]
    assert not run.get("pending_measurement")
    assert not run.get("active_external_submission_warning")
    assert run["shots_spent"] == 2
    assert [shot["status"] for shot in run["trial_measurements"]] == ["timed_out", "measured"]
    # Active compute is 440 + 15 = 455s; 814s of remote submit+collect wait is tracked separately.
    assert run["execution_elapsed_seconds"] == pytest.approx(455.0, abs=0.1)
    assert run["sprint_budget"]["active_spent_ms"] == 455_000
    assert run["sprint_budget"]["active_spent_ms"] < run["sprint_budget"]["active_limit_ms"]
    assert run["external_wait_seconds"] == pytest.approx(814.0, abs=0.1)
    assert run["working_incumbent_head"] == identity.git_head(repo) != base

    _, cold = _store.load_run_state(State(state.root), run["run_id"])
    assert cold["status"] == "completed"
    proj = engine.project_session_next(State(state.root), run["run_id"], clock=lambda: now[0])
    assert proj["external_operations_summary"]["active_count"] == 0
    assert proj["remaining_grants"]["external_wait_seconds"] == pytest.approx(814.0, abs=0.1)
    assert proj["remaining_grants"]["wall_seconds_remaining"] == pytest.approx(745.0, abs=0.1)


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("failure_mode", ["capture_wall_timeout", "capture_failed", "verifier_nonzero_exit"])
def test_capture_termination_after_confirmed_remote_cleanup_settles_without_reconciliation(
    sprint, monkeypatch, failure_mode,
):
    """When remote readback has cleanup_confirmed=True, capture termination settles cleanly with zero false warnings."""
    from ergora.autopilot.workspace.receipts import capture as ws_capture

    state, repo, base, config = sprint
    config["budget"] = {"max_rounds": 2, "wall_seconds": 1200}
    config["measurement_contract"]["shot_limit"] = 3
    now = [20_000.0]
    client = _Collector(state)
    config["measurement_contract"]["provider"] = client.provider
    verifier = Path(config["acceptance_command"]["argv"][-1])
    if failure_mode == "verifier_nonzero_exit":
        verifier.write_text("import sys\nsys.exit(2)\n")
    else:
        verifier.write_text(
            'import hashlib, json, os\n'
            'raw = open(os.environ["ERGORA_MEASUREMENT_RECEIPT"], "rb").read()\n'
            'print(json.dumps({"measurement_ref": hashlib.sha256(raw).hexdigest()}))\n'
        )
    calls: list[str] = []
    attempt_num = [0]

    def command(self, request):
        calls.append(request.role)
        if request.role == "implementer":
            attempt_num[0] += 1
            if attempt_num[0] == 1:
                head = commit_files(repo, "Attempt 1", {"program.py": "RESULT = 101\n"})
            else:
                head = commit_files(repo, "Attempt 2", {"program.py": "RESULT = 102\n"})
            now[0] += 30.0
            reply = {"summary": "Measure", **measure_request(head, "milestone")}
        else:
            manifest = json.loads(request.prompt.split(_projections.REVIEWER_MANIFEST_HEADING + "\n")[1].splitlines()[0])
            reply = {"summary": "Verified", "decision": "approve",
                     **trial_review(measurement_ref=manifest["measurement"]["receipt_sha256"])}
        return workspace_reply(request, reply, read=False)

    orig_collect = client.collect

    def collect_timed_out_confirmed(handle, *, stop_requested):
        now[0] += 600.0
        res = orig_collect(handle, stop_requested=stop_requested)
        assert res is not None
        if attempt_num[0] == 1:
            res["receipt"].pop("paired_samples")
            res["receipt"].update(
                status="timed_out",
                cleanup_confirmed=True,
                quality_passed=False,
                warning_signatures=["Timed out after 600.0s in phase Pending"],
            )
            res["host_summary_markdown"] = "Aborted Pending remote job; cleanup confirmed."
        return res

    monkeypatch.setattr(AntigravityBackend, "command", command)
    monkeypatch.setattr(client, "collect", collect_timed_out_confirmed)

    orig_capture = ws_capture.capture_round_evidence
    injected = [True]

    def failing_capture(*args, **kwargs):
        if injected[0]:
            injected[0] = False
            if failure_mode == "capture_wall_timeout":
                raise identity.CaptureTimeoutError("Wall budget expired during workspace evidence capture")
            if failure_mode == "capture_failed":
                raise OSError("simulated local capture disk error")
        return orig_capture(*args, **kwargs)

    if failure_mode in ("capture_wall_timeout", "capture_failed"):
        monkeypatch.setattr(ws_capture, "capture_round_evidence", failing_capture)

    run = engine.start_run(
        state,
        raw_config=config,
        options=engine.StartOptions(measurement_provider=client, clock=lambda: now[0]),
    )
    expected_status = "awaiting_decision" if failure_mode == "capture_wall_timeout" else "failed"
    expected_op_state = "timed_out" if failure_mode == "capture_wall_timeout" else "failed"
    assert run["status"] == expected_status, run.get("stop_reason")
    assert run["status"] != "needs_reconciliation"
    assert not run.get("pending_measurement")
    assert not run.get("active_external_submission_warning")
    assert run["shots_spent"] == 1
    assert run["external_wait_seconds"] == pytest.approx(600.0, abs=0.1)
    assert run["sprint_budget"]["active_spent_ms"] == 30_000
    assert len(run["terminated_measurements"]) == 1
    term = run["terminated_measurements"][0]
    assert term["cleanup_confirmed"] is True
    assert term["status"] == "timed_out"
    assert term["capture_status"] == expected_op_state
    assert term["ordinal"] == 1

    op = external_ops.operation_for_attempt(state, run["run_id"], term["attempt_id"])
    assert op is not None
    assert op["state"] == expected_op_state
    assert op["result_document"]["kind"] == "measurement_terminated"
    assert op["result_document"]["cleanup_confirmed"] is True
    assert external_ops.has_unresolved_submission(state, run["run_id"], term["attempt_id"]) is False

    # Cold readback journal verification must pass.
    _, cold = _store.load_run_state(State(state.root), run["run_id"])
    assert cold["status"] == expected_status and not cold.get("pending_measurement")
    proj = engine.project_session_next(State(state.root), run["run_id"], clock=lambda: now[0])
    assert proj["external_operations_summary"]["active_count"] == 0

    if failure_mode == "capture_wall_timeout":
        assert run["pending_decision"]["kind"] == "budget_exhausted"
        extended = engine.decide_run(
            State(state.root),
            run["run_id"],
            "extend",
            engine.DecisionOptions(
                expected_decision_id=run["pending_decision"]["decision_id"],
                wall_seconds=2400,
                measurement_provider=client,
                clock=lambda: now[0],
            ),
        )
        assert extended["status"] == "completed", extended.get("stop_reason")
        assert extended["shots_spent"] == 2
        assert len(extended["terminated_measurements"]) == 1
        assert len(extended["trial_measurements"]) == 1
        assert extended["trial_measurements"][0]["ordinal"] == 2
        assert extended["working_incumbent_head"] == identity.git_head(repo) != base


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("cleanup_mode", ["false", "none", "missing", "capture_timeout_after_false"])
def test_capture_termination_with_unconfirmed_cleanup_stays_fail_closed(sprint, monkeypatch, cleanup_mode):
    """Fail-closed safety: cleanup_confirmed=False, None, or missing MUST stay in needs_reconciliation with warning."""
    from ergora.autopilot.workspace.receipts import capture as ws_capture

    state, repo, base, config = sprint
    client = _Collector(state)
    run_id, _ = _remote_run(sprint, monkeypatch, client)
    orig_collect = client.collect

    def unconfirmed_collect(handle, *, stop_requested):
        res = orig_collect(handle, stop_requested=stop_requested)
        assert res is not None
        res["receipt"].pop("paired_samples")
        res["receipt"].update(status="timed_out", quality_passed=False, warning_signatures=["Timed out in Pending"])
        if cleanup_mode in ("false", "capture_timeout_after_false"):
            res["receipt"]["cleanup_confirmed"] = False
        elif cleanup_mode == "none":
            res["receipt"]["cleanup_confirmed"] = None
        else:
            res["receipt"].pop("cleanup_confirmed", None)
        return res

    monkeypatch.setattr(client, "collect", unconfirmed_collect)
    if cleanup_mode == "capture_timeout_after_false":
        monkeypatch.setattr(
            ws_capture,
            "capture_round_evidence",
            lambda *a, **kw: (_ for _ in ()).throw(identity.CaptureTimeoutError("Wall budget expired")),
        )

    run = engine.advance_run(state, run_id, measurement_provider=client)
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    _, cold = _store.load_run_state(State(state.root), run_id)
    pending = cold["pending_measurement"]
    assert pending["op_id"] == f"measurement:{run_id}:1:1"
    assert not cold.get("terminated_measurements")
    assert pending["attempt_id"] in cold["active_external_submission_warning"]
    op = external_ops.operation_for_attempt(state, run_id, pending["attempt_id"])
    assert op is not None and op["state"] == external_ops.RUNNING
    assert external_ops.has_unresolved_submission(state, run_id, pending["attempt_id"]) is True
    assert identity.git_head(repo) != base == cold["working_incumbent_head"]


@pytest.mark.usefixtures("source_task_mcp")
def test_actual_active_wall_exhaustion_still_triggers_budget_limit(sprint, monkeypatch):
    """Negative test: genuinely exhausting active sprint/wall budget before measurement is still blocked."""
    state, repo, _, config = sprint
    config["budget"] = {"max_rounds": 1, "wall_seconds": 120}
    now = [5_000.0]
    client = _Collector(state)
    config["measurement_contract"]["provider"] = client.provider
    Path(config["acceptance_command"]["argv"][-1]).write_text(
        'import hashlib, json, os\n'
        'raw = open(os.environ["ERGORA_MEASUREMENT_RECEIPT"], "rb").read()\n'
        'print(json.dumps({"measurement_ref": hashlib.sha256(raw).hexdigest()}))\n'
    )

    def command(self, request):
        head = commit_files(repo, "Slow writer", {"program.py": "RESULT = 9\n"})
        # Writer genuinely exceeds the 60s active sprint limit before requesting measurement.
        now[0] += 70.0
        return workspace_reply(request, {"summary": "Too late", **measure_request(head, "trial")}, read=False)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    run = engine.start_run(
        state,
        raw_config=config,
        options=engine.StartOptions(measurement_provider=client, clock=lambda: now[0]),
    )
    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    assert not client.sent and run.get("shots_spent", 0) == 0
    assert run["sprint_budget"]["active_spent_ms"] >= 70_000


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("custody_fault", ["capture_identity_value_error", "recovery_request_mismatch"])
def test_custody_value_error_stays_needs_reconciliation_despite_confirmed_cleanup(sprint, monkeypatch, custody_fault):
    """P1 #1: Custody/integrity/request ValueError MUST stay needs_reconciliation even when cleanup_confirmed=True."""
    from ergora.autopilot.workspace.receipts import capture as ws_capture

    state, repo, base, _ = sprint
    client = _Collector(state)
    run_id, _ = _remote_run(sprint, monkeypatch, client)
    orig_collect = client.collect

    def collect_confirmed(handle, *, stop_requested):
        res = orig_collect(handle, stop_requested=stop_requested)
        assert res is not None
        res["receipt"].pop("paired_samples")
        res["receipt"].update(status="timed_out", cleanup_confirmed=True, quality_passed=False)
        return res

    monkeypatch.setattr(client, "collect", collect_confirmed)
    if custody_fault == "capture_identity_value_error":
        monkeypatch.setattr(
            ws_capture,
            "capture_round_evidence",
            lambda *a, **kw: (_ for _ in ()).throw(ValueError("Workspace identity mismatch")),
        )
        run = engine.advance_run(state, run_id, measurement_provider=client)
    else:
        # Crash after record_measurement_readback, then tamper writer request on recovery so recover_inputs raises ValueError.
        with monkeypatch.context() as patch:
            patch.setattr(
                acceptance, "seal_verifier_inputs",
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("crash after readback")),
            )
            with pytest.raises(RuntimeError, match="crash after readback"):
                engine.advance_run(state, run_id, measurement_provider=client)
        with monkeypatch.context() as patch:
            patch.setattr(
                _measurements, "recover_inputs",
                lambda *a, **kw: (_ for _ in ()).throw(ValueError("Recovered measurement differs from the original writer request")),
            )
            run = engine.advance_run(State(state.root), run_id, measurement_provider=client)

    assert run["status"] == "needs_reconciliation", run.get("stop_reason")
    _, cold = _store.load_run_state(State(state.root), run_id)
    assert cold["pending_measurement"]["op_id"] == f"measurement:{run_id}:1:1"
    assert not cold.get("terminated_measurements")
    op = external_ops.operation_for_attempt(state, run_id, cold["pending_measurement"]["attempt_id"])
    assert op is not None and op["state"] == external_ops.RUNNING
    assert identity.git_head(repo) != base == cold["working_incumbent_head"]


@pytest.mark.usefixtures("source_task_mcp")
def test_failed_acceptance_with_unconfirmed_cleanup_never_falls_through_to_succeeded(sprint, monkeypatch):
    """P1 #2: Failed acceptance on a pending measurement without cleanup_confirmed=True must return needs_reconciliation=True."""
    from ergora.autopilot.dispatch import _invocation
    from ergora.autopilot.policy._types import DispatchTicket, ExecContext, LeafOutcome
    from ergora.autopilot.workspace.receipts import capture as ws_capture

    state, repo, _, _ = sprint
    client = _Collector(state)
    run_id, _ = _remote_run(sprint, monkeypatch, client)
    client.wait = True
    waiting = engine.advance_run(state, run_id, measurement_provider=client)
    assert waiting["status"] == "waiting_external"
    attempt_id = waiting["pending_measurement"]["attempt_id"]
    run_dir = _store.run_dir(state, run_id)
    ctx = ExecContext(state, run_dir, measurement_provider=client)
    fake_receipt = {
        "round": 1, "instance": "root/execute", "agent_run_id": attempt_id,
        "round_start_head": waiting["working_incumbent_head"],
        "round_end_head": identity.git_head(repo),
        "acceptance_check": {"passed": False, "reason": "nonzero_exit:2"},
    }
    monkeypatch.setattr(_measurements, "recover_inputs", lambda *a, **kw: {"contract": "a" * 64})
    monkeypatch.setattr(ws_capture, "capture_round_evidence", lambda *a, **kw: (fake_receipt, {"sha256": "b" * 64}))
    monkeypatch.setattr(_invocation, "store_measurement_receipt", lambda *a, **kw: None)

    ticket = DispatchTicket(
        leaf=waiting["leaves"][0],
        agent_run_id=attempt_id,
        input_dir=run_dir,
        input_digest="c" * 64,
        task_text="",
        timeout=60,
        hard_timeout_seconds=60.0,
        inactivity_timeout=60,
        mode="workspace-task-mcp",
        routing={},
        round_num=1,
        project=waiting["project"],
        run_id=run_id,
        workspace_dir=repo,
        measurement_enabled=True,
        acceptance_command=waiting["admission"]["acceptance_command"],
    )
    res = _invocation._capture_workspace_outcome(
        ctx, ticket, LeafOutcome(status="succeeded", summary="ok"), 0.0, lambda: False, recovery=waiting,
    )
    assert res.status == "failed"
    assert res.needs_reconciliation is True

    # P1 #1 (Round 2): custody projection read error MUST also fail closed (never fall through to succeeded!).
    with monkeypatch.context() as patch:
        patch.setattr(
            _store, "load_run_projection",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("projection unreadable")),
        )
        assert _measurements.has_pending_measurement(ctx, run_id, attempt_id) is True
        res_err = _invocation._capture_workspace_outcome(
            ctx, ticket, LeafOutcome(status="succeeded", summary="ok"), 0.0, lambda: False, recovery=waiting,
        )
    assert res_err.status == "failed"
    assert res_err.needs_reconciliation is True


@pytest.mark.usefixtures("source_task_mcp")
@pytest.mark.parametrize("fault_phase", ["submit", "lookup", "collect"])
def test_blocking_provider_exceptions_preserve_active_time_and_single_wait_accounting(sprint, monkeypatch, fault_phase):
    """P2 #6: Provider exceptions after blocking submit/lookup/collect exclude remote wait from active sprint budget."""
    state, repo, _, config = sprint
    config["budget"] = {"max_rounds": 1, "wall_seconds": 2400, "leaf_timeout_seconds": 500}
    now = [2000.0]
    client = _Collector(state)
    run_id, calls = _remote_run(sprint, monkeypatch, client, trial_clock=now)
    orig_submit, orig_lookup, orig_collect = client.submit, client.lookup, client.collect
    armed = [True]

    def adv():
        return engine.advance_run(State(state.root), run_id, measurement_provider=client, clock=lambda: now[0])

    if fault_phase == "submit":
        def failing_submit(*args):
            now[0] += 120.0
            if armed[0]:
                armed[0] = False
                raise ValueError("submit RPC timed out after remote wait")
            return orig_submit(*args)

        monkeypatch.setattr(client, "submit", failing_submit)
        paused = adv()
        assert paused["status"] == "needs_reconciliation", paused.get("stop_reason")
        assert paused["sprint_budget"] == {"active_limit_ms": 500_000, "active_spent_ms": 29_000}
        assert paused["external_wait_seconds"] == pytest.approx(120.0, abs=0.1)
    elif fault_phase == "lookup":
        with monkeypatch.context() as patch:
            patch.setattr(
                external_ops, "bind_external_handle",
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lost ack")),
            )
            with pytest.raises(RuntimeError, match="lost ack"):
                adv()

        def failing_lookup(key):
            now[0] += 120.0
            if armed[0]:
                armed[0] = False
                raise ValueError("lookup RPC failed after wait")
            return orig_lookup(key)

        monkeypatch.setattr(client, "lookup", failing_lookup)
        paused = adv()
        assert paused["status"] == "needs_reconciliation", paused.get("stop_reason")
        assert paused["sprint_budget"] == {"active_limit_ms": 500_000, "active_spent_ms": 29_000}
        assert paused["external_wait_seconds"] == pytest.approx(120.0, abs=0.1)
        done = adv()
        assert done["status"] == "completed", done.get("stop_reason")
        assert done["sprint_budget"] == {"active_limit_ms": 500_000, "active_spent_ms": 32_000}
        assert done["external_wait_seconds"] == pytest.approx(240.0, abs=0.1)
        assert done["working_incumbent_head"] == identity.git_head(repo)
        assert calls == ["implementer", "implementer", "reviewer"]
    else:
        def failing_collect(handle, *, stop_requested):
            now[0] += 120.0
            if armed[0]:
                armed[0] = False
                raise ValueError("collect stream dropped after wait")
            return orig_collect(handle, stop_requested=stop_requested)

        monkeypatch.setattr(client, "collect", failing_collect)
        paused = adv()
        assert paused["status"] == "needs_reconciliation", paused.get("stop_reason")
        assert paused["sprint_budget"] == {"active_limit_ms": 500_000, "active_spent_ms": 29_000}
        assert paused["external_wait_seconds"] == pytest.approx(120.0, abs=0.1)
        done = adv()
        assert done["status"] == "completed", done.get("stop_reason")
        assert done["sprint_budget"] == {"active_limit_ms": 500_000, "active_spent_ms": 32_000}
        assert done["external_wait_seconds"] == pytest.approx(240.0, abs=0.1)
        assert done["working_incumbent_head"] == identity.git_head(repo)
        assert calls == ["implementer", "implementer", "reviewer"]


@pytest.mark.usefixtures("source_task_mcp")
def test_terminated_measurement_retains_writer_provenance_and_rejects_tampering(sprint, monkeypatch):
    """P2 #5 & #6: Terminated measurements retain writer provenance across retries and fail closed on tampering."""
    from ergora.autopilot.workspace.receipts import capture as ws_capture

    state, repo, base, config = sprint
    config["budget"] = {"max_rounds": 2, "wall_seconds": 1200}
    config["measurement_contract"]["shot_limit"] = 3
    now = [30_000.0]
    client = _Collector(state)
    config["measurement_contract"]["provider"] = client.provider
    Path(config["acceptance_command"]["argv"][-1]).write_text(
        'import hashlib, json, os\n'
        'raw = open(os.environ["ERGORA_MEASUREMENT_RECEIPT"], "rb").read()\n'
        'print(json.dumps({"measurement_ref": hashlib.sha256(raw).hexdigest()}))\n'
    )
    attempt_num = [0]

    def command(self, request):
        if request.role == "implementer":
            attempt_num[0] += 1
            head = commit_files(repo, f"Attempt {attempt_num[0]}", {"program.py": f"RESULT = {attempt_num[0]}\n"})
            now[0] += 25.0
            reply = {"summary": "Measure", **measure_request(head, "milestone")}
        else:
            manifest = json.loads(request.prompt.split(_projections.REVIEWER_MANIFEST_HEADING + "\n")[1].splitlines()[0])
            reply = {"summary": "Verified", "decision": "approve",
                     **trial_review(measurement_ref=manifest["measurement"]["receipt_sha256"])}
        return workspace_reply(request, reply, read=False)

    orig_collect = client.collect

    def collect_fn(handle, *, stop_requested):
        now[0] += 300.0
        res = orig_collect(handle, stop_requested=stop_requested)
        assert res is not None
        if attempt_num[0] == 1:
            res["receipt"].pop("paired_samples")
            res["receipt"].update(status="timed_out", cleanup_confirmed=True, quality_passed=False)
        return res

    orig_capture = ws_capture.capture_round_evidence
    injected = [True]

    def capture_once_timeout(*args, **kwargs):
        if injected[0]:
            injected[0] = False
            raise identity.CaptureTimeoutError("Wall budget expired during workspace evidence capture")
        return orig_capture(*args, **kwargs)

    monkeypatch.setattr(AntigravityBackend, "command", command)
    monkeypatch.setattr(client, "collect", collect_fn)
    monkeypatch.setattr(ws_capture, "capture_round_evidence", capture_once_timeout)

    paused = engine.start_run(
        state, raw_config=config, options=engine.StartOptions(measurement_provider=client, clock=lambda: now[0]),
    )
    assert paused["status"] == "awaiting_decision"
    first_attempt = paused["terminated_measurements"][0]["attempt_id"]
    assert first_attempt in paused["terminated_attempts"]
    assert paused["node_states"]["root/execute"]["last_run_id"] == first_attempt

    # P2 #5 (Round 2): Even while attempt_id == writer_id, missing terminated_attempts or mismatched writer status fails closed!
    with state.transaction() as db:
        row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (paused["run_id"],)).fetchone()
        paused_orig = json.loads(row[0])
        no_ret = {k: v for k, v in paused_orig.items() if k != "terminated_attempts"}
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(no_ret), paused["run_id"]))
    with pytest.raises(ValueError, match="Missing retained terminated measurement writer"):
        _store.load_run_state(State(state.root), paused["run_id"])
    with state.transaction() as db:
        bad_status = json.loads(json.dumps(paused_orig))
        bad_status["node_states"]["root/execute"]["status"] = "completed"
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(bad_status), paused["run_id"]))
    with pytest.raises(ValueError, match="Terminated writer state differs from its retained snapshot"):
        _store.load_run_state(State(state.root), paused["run_id"])
    with state.transaction() as db:
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(paused_orig), paused["run_id"]))

    done = engine.decide_run(
        State(state.root),
        paused["run_id"],
        "extend",
        engine.DecisionOptions(
            expected_decision_id=paused["pending_decision"]["decision_id"],
            wall_seconds=2400,
            measurement_provider=client,
            clock=lambda: now[0],
        ),
    )
    assert done["status"] == "completed", done.get("stop_reason")
    assert done["shots_spent"] == 2
    assert done["terminated_measurements"][0]["ordinal"] == 1
    assert done["trial_measurements"][0]["ordinal"] == 2
    assert first_attempt in done["terminated_attempts"]
    assert done["node_states"]["root/execute"]["last_run_id"] != first_attempt
    assert done["working_incumbent_head"] == identity.git_head(repo) != base

    # Cold verification passes on untampered run.
    _, cold = _store.load_run_state(State(state.root), done["run_id"])
    assert cold["status"] == "completed"

    # Removing terminated_attempts MUST fail closed on cold readback.
    with state.transaction() as db:
        row = db.execute("SELECT document FROM autopilot_runs WHERE run_id=?", (done["run_id"],)).fetchone()
        tampered = json.loads(row[0])
        saved_attempts = tampered.pop("terminated_attempts")
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(tampered), done["run_id"]))
    with pytest.raises(ValueError, match="retained terminated measurement writer"):
        _store.load_run_state(State(state.root), done["run_id"])

    # Adding an orphan entry in terminated_attempts MUST also fail closed.
    with state.transaction() as db:
        tampered["terminated_attempts"] = {**saved_attempts, "f" * 32: saved_attempts[first_attempt]}
        db.execute("UPDATE autopilot_runs SET document=? WHERE run_id=?", (json.dumps(tampered), done["run_id"]))
    with pytest.raises(ValueError, match="does not match any terminated measurement"):
        _store.load_run_state(State(state.root), done["run_id"])


def test_measurement_provider_protocol_and_instances(tmp_path):
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    admission = {"workspace_dir": str(workspace), "measurement_contract": {"provider": "demo"}}
    plugin = tmp_path / "provider.py"
    plugin.write_text("""
class Client:
    provider = "demo"
    def submit(self, *args): pass
    lookup = collect = cancel = submit

client = Client()
incomplete = Client()
incomplete.lookup = None
wrong = Client()
wrong.provider = "other"
""")
    for symbol in ("client", "Client"):
        assert measurement_provider.load(f"{plugin}:{symbol}", None, admission).provider == "demo"
    for symbol in ("missing", "incomplete", "wrong"):
        with pytest.raises(ValueError, match="MeasurementProvider"):
            measurement_provider.load(f"{plugin}:{symbol}", None, admission)
    for config in ("[]", '{"key":1,"key":2}', '{"key":NaN}', '{"x":1}'):
        with pytest.raises(ValueError):
            measurement_provider.load(f"{plugin}:client", config, admission)


def test_unified_step_parity_attestation_blocks_dual_path_goodhart():
    candidate, comparator = "a" * 40, "b" * 40
    base_contract = measurement_contract(direction="at_least")
    assert "require_unified_step_parity" not in trial_custody.validate_measurement_contract(base_contract)

    raw_parity_grant = {
        **base_contract,
        "require_unified_step_parity": True,
        "max_weight_delta_err": 1e-3,
        "max_loss_trajectory_err": 5e-3,
    }
    validated = trial_custody.validate_measurement_contract(raw_parity_grant)
    assert validated["require_unified_step_parity"] is True
    assert validated["min_parity_steps"] == 5

    for bad_contract in (
        {**base_contract, "require_unified_step_parity": "yes"},
        {**base_contract, "require_unified_step_parity": True, "min_parity_steps": 0},
        {**base_contract, "require_unified_step_parity": True, "min_parity_steps": True},
        {**base_contract, "require_unified_step_parity": True, "max_weight_delta_err": -0.1},
        {**base_contract, "require_unified_step_parity": True, "max_weight_delta_err": float("nan")},
        {**base_contract, "require_unified_step_parity": True, "max_loss_trajectory_err": float("inf")},
        {**base_contract, "require_unified_step_parity": True, "max_loss_trajectory_err": True},
        # Thresholds without require_unified_step_parity=True MUST be rejected fail-closed!
        {**base_contract, "min_parity_steps": 5},
        {**base_contract, "require_unified_step_parity": False, "min_parity_steps": 5},
        {**base_contract, "max_weight_delta_err": 1e-3},
        {**base_contract, "require_unified_step_parity": False, "max_weight_delta_err": 1e-3},
        {**base_contract, "max_loss_trajectory_err": 5e-3},
        {**base_contract, "require_unified_step_parity": False, "max_loss_trajectory_err": 5e-3},
    ):
        with pytest.raises(ValueError, match="measurement_contract"):
            trial_custody.validate_measurement_contract(bad_contract)

    grant = trial_custody.frozen_contract(raw_parity_grant, "c" * 64)
    intent = trial_custody.validate_measure_request(
        {"candidate_commit": candidate, "configuration_ref": "matched", "purpose": "milestone"},
        run_id="a" * 16,
        round=1,
        ordinal=1,
        configuration_sha256=grant["configurations"]["matched"],
    )
    reserved = trial_custody.reserved_contract(grant, intent, comparator)
    assert reserved["require_unified_step_parity"] is True
    assert reserved["min_parity_steps"] == 5

    good_att = {
        "entrypoint_id": "train.run_train_step",
        "timed_path_matches_parity_path": True,
        "step_count": 5,
        "weight_delta_max_err": 5e-4,
        "loss_trajectory_max_err": 1e-3,
        "grad_norm_finite": True,
    }
    base_receipt = {
        "run_id": reserved["run_id"],
        "round": reserved["round"],
        "ordinal": reserved["ordinal"],
        "op_id": reserved["op_id"],
        "request_sha256": reserved["request_sha256"],
        "producer_kind": "pinned_local_verifier",
        "candidate_commit": candidate,
        "comparator_commit": comparator,
        "package_sha256": reserved["package_sha256"],
        "candidate_ref": reserved["candidate_ref"],
        "workload_digest": reserved["workload_digest"],
        "contract_sha256": reserved["contract_sha256"],
        "evaluator_digest": reserved["evaluator_digest"],
        "hardware_class": reserved["hardware_class"],
        "scoring_window_digest": reserved["scoring_window_digest"],
        "comparison_policy_digest": reserved["comparison_policy_digest"],
        "metric": reserved["metric"],
        "unit": reserved["unit"],
        "direction": reserved["direction"],
        "status": "measured",
        "quality_passed": True,
        "cleanup_confirmed": True,
        "profiled": False,
        "paired_samples": [[10.0, 12.0], [10.0, 12.0], [10.0, 12.0]],
    }

    # Missing parity_attestation when required -> fail closed.
    assert trial_custody.comparable_gain(base_receipt, reserved) is None

    # Adversarial dual-path Goodhart cases MUST all fail closed (return None).
    for bad_att in (
        {**good_att, "timed_path_matches_parity_path": False},
        {**good_att, "step_count": 4},
        {**good_att, "grad_norm_finite": False},
        {**good_att, "weight_delta_max_err": 2e-3},
        {**good_att, "loss_trajectory_max_err": 6e-3},
    ):
        receipt = {**base_receipt, "parity_attestation": bad_att}
        bound = {**reserved, "authenticated_receipts": {reserved["op_id"]: trial_custody.canonical_receipt_digest(receipt)}}
        assert trial_custody.comparable_gain(receipt, bound) is None
        assert trial_custody.is_promotion_eligible_measurement(receipt, admitted_contract=bound) is False

    # Valid unified-step parity attestation -> returns real comparable gain.
    valid_receipt = {**base_receipt, "parity_attestation": good_att}
    valid_bound = {**reserved, "authenticated_receipts": {reserved["op_id"]: trial_custody.canonical_receipt_digest(valid_receipt)}}
    assert trial_custody.comparable_gain(valid_receipt, valid_bound) is True
    assert trial_custody.is_promotion_eligible_measurement(valid_receipt, admitted_contract=valid_bound) is True

    # Malformed parity_attestation is rejected fail-closed even when require_unified_step_parity is False.
    relaxed_contract = {k: v for k, v in reserved.items() if k not in (
        "require_unified_step_parity", "min_parity_steps", "max_weight_delta_err", "max_loss_trajectory_err",
    )}
    for malformed in (
        {**good_att, "entrypoint_id": ""},
        {**good_att, "step_count": True},
        {**good_att, "step_count": -1},
        {**good_att, "weight_delta_max_err": float("nan")},
        {**good_att, "loss_trajectory_max_err": float("inf")},
        {**good_att, "grad_norm_finite": 1},
        {**good_att, "extra": True},
    ):
        bad_receipt = {**base_receipt, "parity_attestation": malformed}
        with pytest.raises(ValueError, match="parity_attestation"):
            trial_custody.validate_measurement_receipt(bad_receipt)
        assert trial_custody.comparable_gain(bad_receipt, relaxed_contract) is None

    for falsified_flag in (
        {**good_att, "timed_path_matches_parity_path": False},
        {**good_att, "grad_norm_finite": False},
    ):
        assert trial_custody.comparable_gain({**base_receipt, "parity_attestation": falsified_flag}, relaxed_contract) is None

    # Unvalidated contract with stray parity threshold and require_unified_step_parity=False MUST fail closed!
    for stray_key, stray_val in (("min_parity_steps", 5), ("max_weight_delta_err", 1e-3), ("max_loss_trajectory_err", 5e-3)):
        assert trial_custody.comparable_gain(valid_receipt, {**relaxed_contract, stray_key: stray_val}) is None
        assert trial_custody.comparable_gain(
            valid_receipt, {**relaxed_contract, "require_unified_step_parity": False, stray_key: stray_val},
        ) is None


def test_scan_optimization_risk_flags_detects_goodhart_patterns_without_false_positives():
    diff_risky = "\n".join([
        "--- a/train.py",
        "+++ b/train.py",
        "@@ -1,5 +1,12 @@",
        "-loss_scale = 4096",
        "-torch.ops.aten._old_op(x)",
        "+# torch.ops.aten._commented_op(x)",
        "+# loss_scale = 4096",
        "+x = y  # torch._C._comment_only()",
        "+out = torch.ops.aten._scaled_dot_product_flash_attention_backward(q, k, v)",
        "+loss_scale = 128",
        "+def forward_eval(self, x):",
        "+    return self.net(x.float())",
        "+if self.training:",
        "+    out = fast_bf16_kernel(x)",
    ])
    flags = trial_custody.scan_optimization_risk_flags(diff_risky)
    codes = [item["code"] for item in flags]
    assert codes == [
        "private_aten_internal_op",
        "unguarded_fixed_loss_scale",
        "train_eval_path_divergence",
        "train_eval_path_divergence",
    ]
    assert all(set(item.keys()) == {"code", "line", "summary"} for item in flags)
    assert not any("commented" in item["line"] or "old_op" in item["line"] for item in flags)

    # GradScaler / dynamic overflow check suppresses unguarded_fixed_loss_scale; normal scale & dropout stay clean.
    diff_clean = "\n".join([
        "+++ b/train.py",
        "+scaler = torch.cuda.amp.GradScaler(init_scale=4096.0)",
        "+loss_scale = 4096.0",
        "+scale = 0.125",
        "+if self.training:",
        "+    x = dropout(x)",
    ])
    assert trial_custody.scan_optimization_risk_flags(diff_clean) == []

    # Per-file context isolation: GradScaler in file A must NOT mask fixed loss_scale in file B,
    # and bfloat16 in file D must NOT falsely trigger train_eval_path_divergence on dropout in file C.
    diff_multifile = "\n".join([
        "diff --git a/utils.py b/utils.py",
        "--- a/utils.py",
        "+++ b/utils.py",
        "+scaler = torch.cuda.amp.GradScaler()",
        "+loss.backward()",
        "diff --git a/train.py b/train.py",
        "--- a/train.py",
        "+++ b/train.py",
        "+loss_scale = 4096",
        "diff --git a/model.py b/model.py",
        "--- a/model.py",
        "+++ b/model.py",
        "+if self.training:",
        "+    x = dropout(x)",
        "diff --git a/kernels.py b/kernels.py",
        "--- a/kernels.py",
        "+++ b/kernels.py",
        "+dtype = torch.bfloat16",
    ])
    mf_flags = trial_custody.scan_optimization_risk_flags(diff_multifile)
    assert [(item["code"], item["line"]) for item in mf_flags] == [
        ("unguarded_fixed_loss_scale", "loss_scale = 4096"),
    ]


def test_acceptance_command_normalization_hygiene_for_locks_overlay_and_test_floor():
    base = profiles._normalize_acceptance_command({"argv": ["pytest", "-q"]})
    assert set(base.keys()) == {"argv", "timeout_seconds", "isolation", "expose_output", "read_only_detached"}

    normalized = profiles._normalize_acceptance_command({
        "argv": ["pytest", "-q"],
        "immutable_paths": ["tests/protected/", "tests/oracle.py", "tests/protected"],
        "overlay_from_baseline": ["tests/baseline_test.py", "tests/golden/"],
        "min_tests_executed": 3,
        "junit_xml_relpath": "reports/junit.xml",
    })
    assert normalized["immutable_paths"] == ["tests/oracle.py", "tests/protected"]
    assert normalized["overlay_from_baseline"] == ["tests/baseline_test.py", "tests/golden"]
    assert normalized["min_tests_executed"] == 3
    assert normalized["junit_xml_relpath"] == "reports/junit.xml"
    assert profiles._normalize_acceptance_command(normalized) == normalized

    for bad in (
        {"argv": ["true"], "immutable_paths": ["/etc/passwd"]},
        {"argv": ["true"], "immutable_paths": ["../escape"]},
        {"argv": ["true"], "immutable_paths": [""]},
        {"argv": ["true"], "immutable_paths": [".git/config"]},
        {"argv": ["true"], "immutable_paths": ["tests\x00bad"]},
        {"argv": ["true"], "overlay_from_baseline": ["tests\\win"]},
        {"argv": ["true"], "immutable_paths": ["tests/a"], "overlay_from_baseline": ["tests/a/b.py"]},
        {"argv": ["true"], "immutable_paths": ["tests/a/b.py"], "overlay_from_baseline": ["tests/a"]},
        {"argv": ["true"], "min_tests_executed": 0},
        {"argv": ["true"], "min_tests_executed": True},
        {"argv": ["true"], "junit_xml_relpath": "../junit.xml"},
        {"argv": ["true"], "read_only_detached": True, "junit_xml_relpath": "junit.xml"},
        {"argv": ["true"], "read_only_detached": True, "min_tests_executed": 1},
    ):
        with pytest.raises(ValueError):
            profiles._normalize_acceptance_command(bad)

    # pinned_offline_verifier does not provision scratch JUnit XML and must be rejected at admission/profile check.
    with pytest.raises(ValueError, match="strict_acceptance"):
        sandbox.acceptance_profile(
            {
                "argv": [sys.executable, "-I", "-B", "/tmp/verifier.py"],
                "verifier_sha256": "a" * 64,
                "min_tests_executed": 1,
            },
            measurement_inputs=True,
        )
    with pytest.raises(ValueError, match="strict_acceptance"):
        sandbox.acceptance_profile(
            {
                "argv": [sys.executable, "-I", "-B", "/tmp/verifier.py"],
                "verifier_sha256": "a" * 64,
                "junit_xml_relpath": "junit.xml",
            },
            measurement_inputs=True,
        )


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.parametrize("tamper", ["modify", "delete", "add", "untouched"])
def test_immutable_paths_rejects_tamper_and_passes_untouched(tmp_path, monkeypatch, tamper):
    use_host_acceptance_abi(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline = init_git_repo(repo, {
        "app.py": "VALUE = 1\n",
        "tests/protected/oracle.py": "EXPECTED = 2\n",
        "tests/protected_extra.py": "EXTRA = 1\n",
    })
    config = {
        "workspace_dir": str(repo),
        "acceptance_command": {
            "argv": [sys.executable, "-c", "import app; assert app.VALUE == 2"],
            "immutable_paths": ["tests/protected/"],
        },
    }
    admission: dict = {}
    _admission.attach_workspace_admission(state, config, {}, admission)
    spec = admission["acceptance_command"]

    if tamper == "modify":
        end_head = commit_files(repo, "tamper modify", {"app.py": "VALUE = 2\n", "tests/protected/oracle.py": "EXPECTED = 99\n"})
    elif tamper == "delete":
        (repo / "tests/protected/oracle.py").unlink()
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "tamper delete")
        end_head = identity.git_head(repo)
    elif tamper == "add":
        end_head = commit_files(repo, "tamper add", {"app.py": "VALUE = 2\n", "tests/protected/injected.py": "X = 1\n"})
    else:
        end_head = commit_files(repo, "legit edit", {"app.py": "VALUE = 2\n", "tests/protected_extra.py": "EXTRA = 2\n"})

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    req = identity.CaptureRequest("root/develop", f"run-{tamper}", 1, baseline, baseline, None, acceptance_command=spec)
    receipt, _ = capture.capture_round_evidence(run_dir, repo, req)
    check = receipt["acceptance_check"]
    if tamper == "untouched":
        assert check["passed"] is True
        assert acceptance.producer_acceptance_verdict(receipt, spec, "develop") == "passed"
    else:
        assert check["passed"] is False
        assert check["reason"] == "immutable_path_modified"
        expected_path = "tests/protected/injected.py" if tamper == "add" else "tests/protected/oracle.py"
        assert check["violating_paths"] == [expected_path]
        assert check["head"] == end_head
        assert acceptance.producer_acceptance_verdict(receipt, spec, "develop") == "rejected"


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_overlay_from_baseline_blocks_weakened_tests_and_runs_new_tests(tmp_path, monkeypatch):
    use_host_acceptance_abi(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline = init_git_repo(repo, {
        "app.py": "def add(a, b):\n    return a + b\n",
        "tests/locked/test_baseline_a.py": (
            "import app\n"
            "def test_add_baseline_a():\n"
            "    assert app.add(2, 3) == 5\n"
        ),
        "tests/locked/test_baseline_b.py": (
            "import app\n"
            "def test_add_baseline_b():\n"
            "    assert app.add(4, 6) == 10\n"
        ),
    })
    runner_code = (
        "import importlib.util, os, pathlib, sys\n"
        "sys.path.insert(0, '.')\n"
        "assert not pathlib.Path('tests/locked/conftest.py').exists(), 'rogue conftest leaked!'\n"
        "cases = []\n"
        "for path in sorted(pathlib.Path('tests').rglob('*test*.py')):\n"
        "    spec = importlib.util.spec_from_file_location(path.stem, path)\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(mod)\n"
        "    for name in sorted(dir(mod)):\n"
        "        if name.startswith('test_'):\n"
        "            getattr(mod, name)()\n"
        "            cases.append(f'<testcase name=\"{name}\"/>')\n"
        "xml = f'<testsuite tests=\"{len(cases)}\" skipped=\"0\" failures=\"0\" errors=\"0\">' + ''.join(cases) + '</testsuite>'\n"
        "pathlib.Path(os.environ['ERGORA_ACCEPTANCE_JUNIT_XML']).write_text(xml)\n"
    )
    config = {
        "workspace_dir": str(repo),
        "acceptance_command": {
            "argv": [sys.executable, "-c", runner_code],
            "overlay_from_baseline": ["tests/locked/"],
            "min_tests_executed": 3,
        },
    }
    admission: dict = {}
    _admission.attach_workspace_admission(state, config, {}, admission)
    spec = admission["acceptance_command"]

    # Agent breaks app.py, weakens test_baseline_a.py, DELETES test_baseline_b.py, and ADDS rogue conftest.py
    # under tests/locked/ -> complete-prefix overlay discards conftest.py, restores both baseline tests, and FAILS!
    git(repo, "rm", "-q", "tests/locked/test_baseline_b.py")
    commit_files(repo, "broken app with weakened/deleted/injected locked tests", {
        "app.py": "def add(a, b):\n    return 0\n",
        "tests/locked/test_baseline_a.py": "def test_add_baseline_a():\n    assert True\n",
        "tests/locked/conftest.py": "INJECTED = True\n",
        "tests/test_new.py": "def test_new_feature():\n    assert True\n",
    })
    run_dir_fail = tmp_path / "run-fail"
    run_dir_fail.mkdir()
    req_fail = identity.CaptureRequest("root/develop", "overlay-fail", 1, baseline, baseline, None, acceptance_command=spec)
    receipt_fail, _ = capture.capture_round_evidence(run_dir_fail, repo, req_fail)
    assert receipt_fail["acceptance_check"]["executed"] is True
    assert receipt_fail["acceptance_check"]["passed"] is False
    assert receipt_fail["acceptance_check"]["exit_code"] not in (None, 0)

    # Agent fixes app.py and keeps new test outside overlay prefix (while locked tests remain tampered in candidate commit)
    # -> complete-prefix overlay restores baseline_a + baseline_b, strips rogue conftest.py, AND runs test_new.py (3 total)!
    commit_files(repo, "fixed app with new test", {
        "app.py": "def add(a, b):\n    return a + b\n",
        "tests/test_new.py": "import app\ndef test_new_feature():\n    assert app.add(10, 5) == 15\n",
    })
    run_dir_pass = tmp_path / "run-pass"
    run_dir_pass.mkdir()
    req_pass = identity.CaptureRequest("root/develop", "overlay-pass", 2, baseline, baseline, None, acceptance_command=spec)
    receipt_pass, _ = capture.capture_round_evidence(run_dir_pass, repo, req_pass)
    assert receipt_pass["acceptance_check"]["passed"] is True
    assert receipt_pass["acceptance_check"]["tests_executed"] == 3
    assert acceptance.producer_acceptance_verdict(receipt_pass, spec, "develop") == "passed"


def test_junit_xml_parser_counts_concrete_testcases_once_and_rejects_inconsistencies():
    # Nested <testsuite> elements MUST count each concrete <testcase> once (2, NOT 4!).
    nested = (
        b'<testsuites tests="2" skipped="0" failures="0" errors="0">'
        b'<testsuite tests="2" skipped="0" failures="0" errors="0">'
        b'<testsuite tests="2" skipped="0" failures="0" errors="0">'
        b'<testcase name="a"/><testcase name="b"/>'
        b'</testsuite></testsuite></testsuites>'
    )
    assert acceptance._parse_junit_xml_executed(nested) == 2

    # Concrete testcases with 1 skipped -> 2 executed.
    with_skip = (
        b'<testsuite tests="3" skipped="1" failures="0" errors="0">'
        b'<testcase name="a"/><testcase name="b"/><testcase name="c"><skipped/></testcase>'
        b'</testsuite>'
    )
    assert acceptance._parse_junit_xml_executed(with_skip) == 2

    # Summary-only, contradictory counts, nested failures, huge/non-ASCII integers, DTD -> all fail closed (None)!
    for invalid in (
        b'<testsuite tests="5" skipped="0" failures="0" errors="0"/>',
        b'<testsuite tests="3" skipped="0"><testcase name="a"/><testcase name="b"/></testsuite>',
        b'<testsuite tests="2" skipped="0"><testcase name="a"/><testcase name="b"><skipped/></testcase></testsuite>',
        b'<testsuite tests="1" failures="0"><testcase name="a"><failure/></testcase></testsuite>',
        b'<testsuite tests="1" failures="1"><testcase name="a"><failure/></testcase></testsuite>',
        b'<testsuite tests="99999999999999999999"><testcase name="a"/></testsuite>',
        '<testsuite tests="²"><testcase name="a"/></testsuite>'.encode(),
        b'<!DOCTYPE foo><testsuite tests="1"><testcase name="a"/></testsuite>',
        b'not-xml',
    ):
        assert acceptance._parse_junit_xml_executed(invalid) is None, invalid


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
@pytest.mark.parametrize(("case", "script", "expected_pass", "expected_count"), [
    ("sys_exit_0", "import sys; sys.exit(0)", False, None),
    # Forged stdout without JUnit XML MUST fail closed!
    ("forged_stdout_only", "print('5 passed in 0.01s')", False, None),
    (
        "all_skipped_junit",
        "import os, pathlib; pathlib.Path(os.environ['ERGORA_ACCEPTANCE_JUNIT_XML']).write_text("
        "'<testsuite tests=\"3\" skipped=\"3\" failures=\"0\" errors=\"0\">"
        "<testcase name=\"a\"><skipped/></testcase>"
        "<testcase name=\"b\"><skipped/></testcase>"
        "<testcase name=\"c\"><skipped/></testcase></testsuite>')",
        False,
        0,
    ),
    (
        "summary_only_forged_junit",
        "import os, pathlib; pathlib.Path(os.environ['ERGORA_ACCEPTANCE_JUNIT_XML']).write_text("
        "'<testsuite tests=\"5\" skipped=\"0\" failures=\"0\" errors=\"0\"/>')",
        False,
        None,
    ),
    (
        "corrupt_junit_still_persists_outcome",
        "import os, pathlib; pathlib.Path(os.environ['ERGORA_ACCEPTANCE_JUNIT_XML']).write_text('<broken')",
        False,
        None,
    ),
    (
        "passing_junit",
        "import os, pathlib; pathlib.Path(os.environ['ERGORA_ACCEPTANCE_JUNIT_XML']).write_text("
        "'<testsuites><testsuite tests=\"3\" skipped=\"1\" failures=\"0\" errors=\"0\">"
        "<testcase name=\"a\"/><testcase name=\"b\"/><testcase name=\"c\"><skipped/></testcase>"
        "</testsuite></testsuites>')",
        True,
        2,
    ),
])
def test_min_tests_executed_floor_blocks_empty_and_skipped_runs(
    tmp_path, monkeypatch, case, script, expected_pass, expected_count,
):
    use_host_acceptance_abi(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline = init_git_repo(repo, {"app.py": "OK = True\n"})
    config = {
        "workspace_dir": str(repo),
        "acceptance_command": {
            "argv": [sys.executable, "-c", script],
            "min_tests_executed": 2,
        },
    }
    admission: dict = {}
    _admission.attach_workspace_admission(state, config, {}, admission)
    spec = admission["acceptance_command"]
    run_dir = tmp_path / f"run-{case}"
    run_dir.mkdir()
    persisted: list[bool] = []
    orig_persist = acceptance._persist_acceptance_outcome

    def spy_persist(*args, **kwargs):
        persisted.append(True)
        return orig_persist(*args, **kwargs)

    monkeypatch.setattr(acceptance, "_persist_acceptance_outcome", spy_persist)
    req = identity.CaptureRequest("root/develop", f"floor-{case}", 1, baseline, baseline, None, acceptance_command=spec)
    receipt, _ = capture.capture_round_evidence(run_dir, repo, req)
    check = receipt["acceptance_check"]
    assert persisted, "Terminal subprocess outcome must always be persisted even on JUnit parse failure"
    assert check["passed"] is expected_pass
    assert check.get("tests_executed") == expected_count
    if expected_pass:
        assert check["reason"] == "passed"
        assert acceptance.producer_acceptance_verdict(receipt, spec, "develop") == "passed"
    else:
        assert check["reason"] == "insufficient_tests_executed"
        assert acceptance.producer_acceptance_verdict(receipt, spec, "develop") == "rejected"


def test_materialize_commit_blocks_multi_hop_symlink_escape_loops_and_dir_collisions(tmp_path):
    from ergora.autopilot.workspace.git import objects as ws_objects

    # 1. Multi-hop symlink escape: a/link -> ../z1/z2/z3/../../../etc/hostname + z1..z3 -> .
    repo_escape = tmp_path / "repo-escape"
    init_git_repo(repo_escape, {"README.md": "ok\n"})
    (repo_escape / "a").mkdir()
    os.symlink("../z1/z2/z3/../../../etc/hostname", repo_escape / "a" / "link")
    for name in ("z1", "z2", "z3"):
        os.symlink(".", repo_escape / name)
    git(repo_escape, "add", "-A")
    git(repo_escape, "commit", "-qm", "multi-hop symlink escape")
    escape_head = identity.git_head(repo_escape)
    assert escape_head is not None
    ok, _, err = ws_objects._materialize_commit_readonly(
        repo_escape, escape_head, tmp_path / "mat-escape", deadline=None, stop_requested=None,
    )
    assert ok is False and "escapes materialized tree" in err

    # 2. Symlink loop: l1 -> l2, l2 -> l1
    repo_loop = tmp_path / "repo-loop"
    init_git_repo(repo_loop, {"README.md": "ok\n"})
    os.symlink("l2", repo_loop / "l1")
    os.symlink("l1", repo_loop / "l2")
    git(repo_loop, "add", "-A")
    git(repo_loop, "commit", "-qm", "symlink loop")
    loop_head = identity.git_head(repo_loop)
    assert loop_head is not None
    ok, _, err = ws_objects._materialize_commit_readonly(
        repo_loop, loop_head, tmp_path / "mat-loop", deadline=None, stop_requested=None,
    )
    assert ok is False and "Symlink loop" in err

    # 3. Crafted raw Git tree with dir-vs-symlink collision (40000 sub + 120000 sub)
    repo_collide = tmp_path / "repo-collide"
    init_git_repo(repo_collide, {"sub/file.txt": "hello\n"})
    sub_tree_oid = subprocess.check_output(["git", "-C", str(repo_collide), "rev-parse", "HEAD:sub"], text=True).strip()
    link_blob_oid = subprocess.check_output(
        ["git", "-C", str(repo_collide), "hash-object", "-w", "--stdin"], input=".", text=True,
    ).strip()
    raw_tree = (
        b"40000 sub\x00" + bytes.fromhex(sub_tree_oid)
        + b"120000 sub\x00" + bytes.fromhex(link_blob_oid)
    )
    bad_tree_oid = subprocess.check_output(
        ["git", "-C", str(repo_collide), "hash-object", "--literally", "-t", "tree", "-w", "--stdin"], input=raw_tree,
    ).decode().strip()
    bad_commit = subprocess.check_output(
        ["git", "-C", str(repo_collide), "commit-tree", bad_tree_oid, "-m", "dir/symlink collision"], text=True,
    ).strip()
    ok, _, err = ws_objects._materialize_commit_readonly(
        repo_collide, bad_commit, tmp_path / "mat-collide", deadline=None, stop_requested=None,
    )
    assert ok is False and "Duplicate or colliding commit tree path" in err

    # 4. Legitimate intra-tree symlink still succeeds.
    repo_ok = tmp_path / "repo-ok"
    init_git_repo(repo_ok, {"app.py": "X = 1\n"})
    os.symlink("app.py", repo_ok / "link.py")
    git(repo_ok, "add", "-A")
    git(repo_ok, "commit", "-qm", "valid intra-tree symlink")
    ok_head = identity.git_head(repo_ok)
    assert ok_head is not None
    mat_ok_dir = tmp_path / "mat-ok"
    ok, manifest, err = ws_objects._materialize_commit_readonly(
        repo_ok, ok_head, mat_ok_dir, deadline=None, stop_requested=None,
    )
    assert ok is True and err == "" and "link.py" in manifest
    # Clean up read-only permissions so pytest tmp_path cleanup succeeds cleanly.
    os.chmod(mat_ok_dir, 0o700)


@pytest.mark.skipif(not landlock.probe_landlock().supported, reason="Linux Landlock")
def test_optimization_risk_flags_surface_only_on_measurement_runs_as_advisory(tmp_path, monkeypatch):
    from ergora.autopilot.workspace.receipts import evidence as ws_evidence
    from ergora.autopilot.workspace.receipts import report as ws_report

    use_host_acceptance_abi(monkeypatch)
    state = State(tmp_path / "state")
    repo = tmp_path / "repo"
    baseline = init_git_repo(repo, {"train.py": "def run_train_step(x):\n    return x\n"})
    verifier = tmp_path / "verifier.py"
    verifier.write_text(
        "import json, os, pathlib\n"
        "contract = json.loads(pathlib.Path(os.environ['ERGORA_MEASUREMENT_CONTRACT']).read_text())\n"
        "receipt = {\n"
        "  'run_id': contract['run_id'], 'round': contract['round'], 'ordinal': contract['ordinal'],\n"
        "  'op_id': contract['op_id'], 'request_sha256': contract['request_sha256'],\n"
        "  'producer_kind': 'pinned_local_verifier', 'candidate_commit': contract['candidate_commit'],\n"
        "  'comparator_commit': contract['comparator_commit'], 'package_sha256': contract['package_sha256'],\n"
        "  'candidate_ref': contract['candidate_ref'], 'workload_digest': contract['workload_digest'],\n"
        "  'contract_sha256': contract['contract_sha256'], 'evaluator_digest': contract['evaluator_digest'],\n"
        "  'hardware_class': contract['hardware_class'], 'scoring_window_digest': contract['scoring_window_digest'],\n"
        "  'comparison_policy_digest': contract['comparison_policy_digest'],\n"
        "  'metric': contract['metric'], 'unit': contract['unit'], 'direction': contract['direction'],\n"
        "  'status': 'measured', 'quality_passed': True, 'cleanup_confirmed': True, 'profiled': False,\n"
        "  'paired_samples': [[12.0, 10.0], [12.0, 10.0], [12.0, 10.0]],\n"
        "}\n"
        "print(json.dumps(receipt))\n"
    )

    candidate = commit_files(repo, "risky optimization edit", {
        "train.py": (
            "def run_train_step(x):\n"
            "    loss_scale = 4096\n"
            "    return torch.ops.aten._scaled_dot_product_flash_attention_backward(x)\n"
        ),
    })

    # 1. Dev-loop (non-verifier) run: zero optimization_risk_flags noise.
    dev_cfg = {"workspace_dir": str(repo), "acceptance_command": {"argv": [sys.executable, "-c", "pass"]}}
    dev_adm: dict = {}
    _admission.attach_workspace_admission(state, dev_cfg, {}, dev_adm)
    dev_dir = tmp_path / "dev-run"
    dev_dir.mkdir()
    dev_req = identity.CaptureRequest("root/develop", "dev-1", 1, baseline, baseline, None, acceptance_command=dev_adm["acceptance_command"])
    dev_receipt, _ = capture.capture_round_evidence(dev_dir, repo, dev_req)
    assert dev_receipt["acceptance_check"]["passed"] is True
    assert "optimization_risk_flags" not in dev_receipt["acceptance_check"]

    # 2. Measurement-enabled run: advisory flags surfaced in receipt, workspace summary, and measurement_manifest (not vetoed!).
    mc = measurement_contract()
    meas_cfg = {
        "workspace_dir": str(repo),
        "measurement_contract": mc,
        "acceptance_command": {"argv": [sys.executable, "-I", "-B", str(verifier)]},
    }
    meas_adm: dict = {"trial_roles": {"writer": "root/execute", "reviewer": "root/review"}}
    _admission.attach_workspace_admission(state, meas_cfg, {}, meas_adm)
    grant = meas_adm["measurement_contract"]
    meas_dir = tmp_path / ("b" * 16)
    meas_dir.mkdir()
    intent = trial_custody.validate_measure_request(
        {"candidate_commit": candidate, "configuration_ref": "matched", "purpose": "milestone"},
        run_id=meas_dir.name,
        round=1,
        ordinal=1,
        configuration_sha256=grant["configurations"]["matched"],
    )
    contract = trial_custody.reserved_contract(grant, intent, baseline)
    refs = acceptance.seal_verifier_inputs(meas_dir, admitted_contract=contract)
    spec = {**meas_adm["acceptance_command"], "verifier_inputs": refs}
    meas_req = identity.CaptureRequest("root/execute", "meas-1", 1, baseline, baseline, None, acceptance_command=spec)
    meas_receipt, _ = capture.capture_round_evidence(meas_dir, repo, meas_req)
    check = meas_receipt["acceptance_check"]
    assert check["passed"] is True
    assert check["is_promotion_eligible_measurement"] is True
    codes = {item["code"] for item in check["optimization_risk_flags"]}
    assert codes == {"private_aten_internal_op", "unguarded_fixed_loss_scale"}

    summary = "\n".join(ws_report.workspace_summary(meas_receipt))
    assert "Optimization Risk Flags (advisory" in summary
    assert "private_aten_internal_op" in summary

    manifest = ws_evidence.measurement_manifest(meas_dir, meas_receipt, contract, check["measurement_ref"])
    assert {item["code"] for item in manifest["optimization_risk_flags"]} == codes
    ws_evidence.verify_host_summary(meas_dir, contract, manifest, None)


@pytest.mark.parametrize("non_advance_label", ["oom", "miss"])
def test_deterministic_non_advancing_milestone_fast_settles_without_llm_review(sprint, non_advance_label):
    """Non-advancing milestone shots discard directly to incumbent without LLM review, and pass cold replay."""
    state, repo, base, config = sprint
    config["budget"]["max_rounds"] = 2
    config["measurement_contract"]["shot_limit"] = 4
    reviews, writer_rounds, candidates, ledgers = [], [], [], []

    def runner(req):
        if req["leaf"]["short_path"] == "review":
            reviews.append(req["round"])
            return _review(req, "advance_incumbent")
        writer_rounds.append(req["round"])
        ledgers.append(_ledger(req))
        head = commit_files(repo, f"Round {req['round']}", {"model.py": f"VALUE = {50 + req['round']}\n"})
        candidates.append(head)
        if req["round"] == 1:
            return _writer(head, "milestone", non_advance_label)
        return _writer(head, "milestone", "matched")

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "completed", run.get("stop_reason")
    assert writer_rounds == [1, 2]
    # Round 1 skipped LLM review; Round 2 promoted through independent LLM review!
    assert reviews == [2]
    assert run["working_incumbent_head"] == candidates[1]
    assert identity.git_head(repo) == candidates[1]

    archive, = run["round_history"]
    assert archive["partial"] is True
    assert "settlement" not in archive
    assert archive["node_states"]["root/review"]["last_run_id"] is None
    skip = archive["review_skip"]
    assert skip["reason"] == "deterministic_non_advancing_milestone"
    assert skip["candidate_disposition"] == "discard_to_incumbent"
    assert skip["measured_candidate"] == candidates[0]
    assert skip["comparator_commit"] == base
    assert skip["working_incumbent_head"] == base
    assert git(repo, "rev-parse", skip["abandoned_ref"]) == candidates[0]

    # Round 2 ledger saw the fast-settled discard in trajectory and started from incumbent.
    assert ledgers[1]["working_incumbent_head"] == base
    assert ledgers[1]["trajectory"][0]["candidate_disposition"] == "discard_to_incumbent"
    assert ledgers[1]["trajectory"][0]["measured_candidate"] == candidates[0]

    # Cold verification passes cleanly and rejects any forged review_skip tampering (including abandoned_ref!).
    directory, cold = _store.load_run_state(State(state.root), run["run_id"])
    assert cold["working_incumbent_head"] == candidates[1]
    assert not list(directory.glob("*rollback*json"))
    for field, forged in (
        ("working_incumbent_head", candidates[0]),
        ("abandoned_ref", f"refs/ergora/abandoned/{run['run_id']}/r99"),
        ("abandoned_ref", "refs/heads/main"),
    ):
        tampered = json.loads(json.dumps(cold))
        tampered["round_history"][0]["review_skip"][field] = forged
        with pytest.raises(ValueError, match="deterministic non-advancing milestone"):
            _rounds.incumbent_at(tampered, 2, _rounds.trial_slots(tampered))
    # Cold replay also rejects a review_skip archive if an unmaterialized assumption_challenges entry is present.
    tampered_challenge = json.loads(json.dumps(cold))
    tampered_challenge["round_history"][0]["assumption_challenges"] = [{"subject": "parity"}]
    with pytest.raises(ValueError, match="deterministic non-advancing milestone"):
        _rounds.incumbent_at(tampered_challenge, 2, _rounds.trial_slots(tampered_challenge))


def test_non_advancing_milestone_with_risk_flags_still_runs_llm_review(sprint):
    """Deterministic fast-settle never bypasses review when optimization_risk_flags are present."""
    state, repo, base, config = sprint
    config["budget"]["max_rounds"] = 2
    config["measurement_contract"]["shot_limit"] = 4
    reviews = []

    def runner(req):
        if req["leaf"]["short_path"] == "review":
            reviews.append(req["round"])
            return _review(req, "discard_to_incumbent", "request-changes")
        head = commit_files(repo, f"Risky {req['round']}", {
            "model.py": f"loss_scale = 4096\nVALUE = {req['round']}\n",
        })
        return _writer(head, "milestone", "miss")

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert reviews == [1, 2]
    assert "review_skip" not in run["round_history"][0]
    assert run["working_incumbent_head"] == base


def test_non_advancing_milestone_with_unmaterialized_assumption_challenge_still_runs_llm_review(sprint):
    """An unmaterialized writer assumption_challenge (even if advisory/unholdable) must block milestone fast-settle."""
    state, repo, base, config = sprint
    config["budget"]["max_rounds"] = 2
    config["measurement_contract"]["shot_limit"] = 4
    reviews = []

    def runner(req):
        if req["leaf"]["short_path"] == "review":
            reviews.append(req["round"])
            return _review(req, "discard_to_incumbent", "request-changes")
        head = commit_files(repo, f"Challenged {req['round']}", {"model.py": f"VALUE = {200 + req['round']}\n"})
        ledger = _ledger(req)
        base_result = measure_request(head, "milestone", configuration="miss")
        payload = {
            **json.loads(base_result["artifacts"]["response"]),
            "assumption_challenge": {
                "subject": "parity",
                "contract_sha256": ledger["contract_sha256"],
                "claim": "Advisory observation on comparison window.",
                "evidence_refs": [],
                "requested_change": "Review comparison assumptions.",
            },
        }
        return {"status": "succeeded", "result": {"artifacts": {"response": json.dumps(payload)}}}

    run = engine.start_run(state, raw_config=config, options=engine.StartOptions(leaf_runner=runner))
    assert run["status"] == "awaiting_acceptance", run.get("stop_reason")
    assert reviews == [1, 2]
    assert "review_skip" not in run["round_history"][0]
    assert run["working_incumbent_head"] == base

