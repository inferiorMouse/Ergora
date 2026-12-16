"""Tests for pluggable cluster allocators (Slurm, Kubernetes, opt-in local plugins) and read-only GitHub."""

from __future__ import annotations

import http.server
import json
import math
import os
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ergora.issues.remote_readonly import DEFAULT_GITHUB_TOKEN_ENV, GitHubReadOnlyTool, build_readonly_binding
from ergora.runtime.gpu import cluster_allocators


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(
        args=["mock"],
        returncode=returncode,
        stdout=stdout.encode("utf-8"),
        stderr=stderr.encode("utf-8"),
    )


class TestSlurmAllocator:
    def test_active_job_in_squeue_is_never_safe_to_reuse(self) -> None:
        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            assert argv[0] == "squeue"
            return _completed("42100|42100|RUNNING|gpu-node-01|00:12:34\n")

        obs = cluster_allocators.SlurmAllocator(runner=runner).observe_job_release("42100")
        assert obs.release_verdict == "active"
        assert obs.safe_to_reuse_conflicting_allocation is False
        assert obs.details["source"] == "squeue"

    def test_job_array_and_hetjob_with_real_flat_jobidraw_and_direct_task_query(self) -> None:
        # Case A: sibling array task active in squeue (JobID=42100_1, JobIDRaw=42101)
        def squeue_array_runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            assert argv[0] == "squeue"
            return _completed("42100_1|42101|RUNNING|gpu-node-02|00:05:00\n")

        obs_sq = cluster_allocators.SlurmAllocator(runner=squeue_array_runner).observe_job_release("42100")
        assert obs_sq.release_verdict == "active"
        assert obs_sq.safe_to_reuse_conflicting_allocation is False

        # Case B: real Slurm sacct -X uses flat integer JobIDRaw (42100, 42101) alongside JobID (42100_0, 42100_1)
        def sacct_array_runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == "squeue":
                return _completed("")
            assert argv[:2] == ["sacct", "-X"]
            assert any("JobID,JobIDRaw" in token for token in argv)
            return _completed(
                "42100_0|42100|COMPLETED|gpu-node-01|125|2026-12-02T10:00:00|0:0\n"
                "42100_0.batch|42100.batch|COMPLETED|gpu-node-01|125|2026-12-02T10:00:00|0:0\n"
                "42100_1|42101|RUNNING|gpu-node-02|50|Unknown|0:0\n"
            )

        obs_ac = cluster_allocators.SlurmAllocator(runner=sacct_array_runner).observe_job_release("42100")
        assert obs_ac.release_verdict == "active"
        assert obs_ac.safe_to_reuse_conflicting_allocation is False

        # Direct query of individual array task 42100_1 must match JobID column
        obs_task = cluster_allocators.SlurmAllocator(runner=sacct_array_runner).observe_job_release("42100_1")
        assert obs_task.release_verdict == "active"
        assert obs_task.details["rows"][0]["job_id"] == "42100_1"
        assert obs_task.details["rows"][0]["job_id_raw"] == "42101"

        # Case C: heterogeneous job 5077+0 COMPLETED + 5077+1 RUNNING must remain active
        def hetjob_runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == "squeue":
                return _completed("")
            return _completed(
                "5077+0|5077|COMPLETED|gpu-node-01|90|2026-12-02T10:00:00|0:0\n"
                "5077+1|5078|RUNNING|gpu-node-02|30|Unknown|0:0\n"
            )

        obs_het = cluster_allocators.SlurmAllocator(runner=hetjob_runner).observe_job_release("5077")
        assert obs_het.release_verdict == "active"
        assert obs_het.safe_to_reuse_conflicting_allocation is False

    def test_completed_job_with_end_time_is_released(self) -> None:
        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == "squeue":
                return _completed("")
            assert argv[:2] == ["sacct", "-X"]
            return _completed("42100|42100|COMPLETED|gpu-node-01|125|2026-12-02T10:00:00|0:0\n")

        obs = cluster_allocators.SlurmAllocator(runner=runner).observe_job_release("42100")
        assert obs.release_verdict == "released"
        assert obs.safe_to_reuse_conflicting_allocation is True
        assert obs.job_state == "COMPLETED"
        assert len(obs.raw_sha256) == 64

    def test_cancelled_pending_job_with_no_nodes_is_not_allocated(self) -> None:
        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == "squeue":
                return _completed("")
            return _completed("42101|42101|CANCELLED by 1000|None assigned|0|2026-12-02T10:00:00|0:0\n")

        obs = cluster_allocators.SlurmAllocator(runner=runner).observe_job_release("42101")
        assert obs.release_verdict == "not_allocated"
        assert obs.safe_to_reuse_conflicting_allocation is True

    def test_terminal_job_missing_end_timestamp_stays_unknown(self) -> None:
        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == "squeue":
                return _completed("")
            return _completed("42102|42102|FAILED|gpu-node-02|44|Unknown|1:0\n")

        obs = cluster_allocators.SlurmAllocator(runner=runner).observe_job_release("42102")
        assert obs.release_verdict == "unknown"
        assert obs.safe_to_reuse_conflicting_allocation is False

    def test_subprocess_timeout_and_missing_binary_fail_closed_to_unknown(self) -> None:
        def timeout_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(argv, timeout)

        def missing_runner(_argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            raise FileNotFoundError("squeue")

        obs_to = cluster_allocators.SlurmAllocator(runner=timeout_runner).observe_job_release("42100", timeout=5.0)
        assert obs_to.release_verdict == "unknown"
        assert obs_to.safe_to_reuse_conflicting_allocation is False
        assert "timed out" in obs_to.reason

        obs_nf = cluster_allocators.SlurmAllocator(runner=missing_runner).observe_job_release("42100")
        assert obs_nf.release_verdict == "unknown"
        assert obs_nf.safe_to_reuse_conflicting_allocation is False
        assert "not installed" in obs_nf.reason

    def test_rejects_flag_injection_and_nonfinite_timeout(self) -> None:
        allocator = cluster_allocators.SlurmAllocator(runner=lambda _a, _t: _completed(""))
        with pytest.raises(ValueError, match="Invalid Slurm job ID"):
            allocator.observe_job_release("--all")
        with pytest.raises(ValueError, match="Invalid Slurm cluster"):
            allocator.observe_job_release("42100", scope="-p evil")
        for bad_timeout in (math.nan, math.inf, -1.0, 0.0):
            with pytest.raises(ValueError, match="finite positive"):
                allocator.observe_job_release("42100", timeout=bad_timeout)

    def test_observe_quota_parses_sinfo_rows_and_wraps_os_errors(self) -> None:
        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            assert argv[:4] == ["sinfo", "-h", "-o", "%P|%D|%T|%G"]
            return _completed("gpu*|4|idle|gpu:h200:8\ncpu|12|mix|(null)\n")

        snap = cluster_allocators.SlurmAllocator(runner=runner).observe_quota(scope="gpu")
        assert snap.allocator == "slurm"
        assert snap.scope == "gpu"
        assert len(snap.resources["partitions"]) == 2
        assert snap.resources["partitions"][0]["nodes"] == 4

        def missing(_argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            raise FileNotFoundError("sinfo")

        with pytest.raises(ValueError, match="not installed"):
            cluster_allocators.SlurmAllocator(runner=missing).observe_quota()


class TestKubernetesAllocator:
    def test_active_or_terminating_job_is_active(self) -> None:
        job_json = json.dumps(
            {
                "status": {
                    "active": 0,
                    "terminating": 1,
                    "succeeded": 0,
                    "conditions": [{"type": "Failed", "status": "True"}],
                }
            }
        )
        pods_json = json.dumps({"items": []})

        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            return _completed(job_json if "job" in argv else pods_json)

        obs = cluster_allocators.KubernetesAllocator(runner=runner).observe_job_release("train-job-1", scope="ml")
        assert obs.release_verdict == "active"
        assert obs.safe_to_reuse_conflicting_allocation is False
        assert obs.details["terminating"] == 1

    def test_complete_job_with_terminal_pods_is_released(self) -> None:
        job_json = json.dumps(
            {
                "status": {
                    "active": 0,
                    "terminating": 0,
                    "succeeded": 1,
                    "conditions": [{"type": "Complete", "status": "True"}],
                }
            }
        )
        pods_json = json.dumps({"items": [{"status": {"phase": "Succeeded"}}]})

        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            return _completed(job_json if "job" in argv else pods_json)

        obs = cluster_allocators.KubernetesAllocator(runner=runner).observe_job_release("train-job-2", scope="ml")
        assert obs.release_verdict == "released"
        assert obs.safe_to_reuse_conflicting_allocation is True

    def test_failed_job_with_zero_pods_is_not_allocated(self) -> None:
        job_json = json.dumps(
            {
                "status": {
                    "active": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "conditions": [{"type": "Failed", "status": "True"}],
                }
            }
        )
        pods_json = json.dumps({"items": []})

        def runner(argv: list[str], _timeout: float) -> subprocess.CompletedProcess[bytes]:
            return _completed(job_json if "job" in argv else pods_json)

        obs = cluster_allocators.KubernetesAllocator(runner=runner).observe_job_release("train-job-3")
        assert obs.release_verdict == "not_allocated"
        assert obs.safe_to_reuse_conflicting_allocation is True

    def test_malformed_status_fields_and_timeouts_fail_closed_without_crashing(self) -> None:
        bad_status = json.dumps({"status": {"active": "not-an-int"}})
        pods_json = json.dumps({"items": []})
        obs = cluster_allocators.KubernetesAllocator(
            runner=lambda argv, _t: _completed(bad_status if "job" in argv else pods_json)
        ).observe_job_release("train-job-4")
        assert obs.release_verdict == "unknown"
        assert obs.safe_to_reuse_conflicting_allocation is False

        # Malformed PodList (missing items or items: null) must fail closed even for Complete Job
        complete_job = json.dumps(
            {"status": {"active": 0, "succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}}
        )
        for bad_pods in ("{}", '{"items": null}'):
            obs_bad_pods = cluster_allocators.KubernetesAllocator(
                runner=lambda argv, _t, bp=bad_pods: _completed(complete_job if "job" in argv else bp)
            ).observe_job_release("train-job-4")
            assert obs_bad_pods.release_verdict == "unknown"
            assert obs_bad_pods.safe_to_reuse_conflicting_allocation is False

        def timeout_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(argv, timeout)

        obs_to = cluster_allocators.KubernetesAllocator(runner=timeout_runner).observe_job_release("train-job-4")
        assert obs_to.release_verdict == "unknown"
        assert obs_to.safe_to_reuse_conflicting_allocation is False

    def test_accepts_eks_arn_context_and_rejects_invalid_names(self) -> None:
        arn_ctx = "arn:aws:eks:us-east-1:123456789012:cluster/prod-ml@region"
        allocator = cluster_allocators.KubernetesAllocator(context=arn_ctx, runner=lambda _a, _t: _completed("{}"))
        assert allocator.probe()["context"] == arn_ctx
        with pytest.raises(ValueError, match="Invalid Kubernetes Job name"):
            allocator.observe_job_release("--all-namespaces")
        with pytest.raises(ValueError, match="Invalid Kubernetes namespace"):
            allocator.observe_job_release("good-job", scope="BAD_NS")

    def test_observe_quota_parses_resource_quotas(self) -> None:
        rq_json = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "gpu-quota"},
                        "status": {"hard": {"nvidia.com/gpu": "16"}, "used": {"nvidia.com/gpu": "8"}},
                    }
                ]
            }
        )
        snap = cluster_allocators.KubernetesAllocator(runner=lambda _a, _t: _completed(rq_json)).observe_quota(
            scope="ml"
        )
        assert snap.resources["resource_quotas"][0]["name"] == "gpu-quota"


class TestOutOfTreePluginDiscovery:
    @staticmethod
    @contextmanager
    def _safe_root(tmp_path: Path):
        if os.name == "posix":
            uid = os.geteuid()
            try:
                cluster_allocators._validate_ancestors(tmp_path / "probe", uid)
                yield tmp_path
                return
            except ValueError:
                pass
            for candidate in (Path.home() / ".cache", Path.cwd(), Path.home()):
                if not candidate.is_dir():
                    continue
                try:
                    cluster_allocators._validate_ancestors(candidate / "probe", uid)
                except ValueError:
                    continue
                with tempfile.TemporaryDirectory(prefix="ergora-plugin-test-", dir=candidate) as td:
                    root = Path(td)
                    os.chmod(root, 0o700)
                    yield root
                    return
        yield tmp_path

    def _write_plugin(self, plugin_dir: Path, filename: str, body: str, mode: int = 0o600) -> Path:
        plugin_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(plugin_dir, 0o700)
        target = plugin_dir / filename
        target.write_text(body, encoding="utf-8")
        os.chmod(target, mode)
        return target

    def test_plugins_are_disabled_by_default_and_opt_in_loads_strict_owner_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with self._safe_root(tmp_path) as root:
            base = root / "safe"
            base.mkdir(mode=0o700)
            os.chmod(base, 0o700)
            plugin_dir = base / "plugins"
            self._write_plugin(
                plugin_dir,
                "custom_cluster.py",
                """
from ergora.runtime.gpu.cluster_allocators import ClusterAllocator, JobReleaseObservation, QuotaSnapshot

class _CustomAllocator(ClusterAllocator):
    name = "custom-site"
    description = "Out-of-tree test allocator"

    def probe(self):
        return {"allocator": self.name, "available": True}

    def observe_job_release(self, job_id, *, scope=None, timeout=30.0):
        return JobReleaseObservation(
            allocator=self.name, job_id=job_id, scope=scope, job_state="Completed",
            release_verdict="unknown", safe_to_reuse_conflicting_allocation=False,
            observed_at="2026-12-02T00:00:00Z", raw_sha256="0" * 64,
            reason="Platform lacks lease-level release attestation",
        )

    def observe_quota(self, *, scope=None, timeout=30.0):
        return QuotaSnapshot(
            allocator=self.name, scope=scope or "default", observed_at="2026-12-02T00:00:00Z",
            raw_sha256="0" * 64, resources={"pool_gpus": 8}, note="Pool-level snapshot only",
        )

def register_allocators():
    return {"custom-site": _CustomAllocator(), "slurm": _CustomAllocator()}
""",
            )

            # Default call must NOT load plugins even if env var is set
            monkeypatch.setenv(cluster_allocators.PLUGIN_DIR_ENV, str(plugin_dir))
            default_allocs, default_errs = cluster_allocators.discover_allocators()
            assert sorted(default_allocs) == ["k8s", "slurm"]
            assert default_errs == []

            allocators, errors = cluster_allocators.discover_allocators(include_plugins=True, plugin_dir=plugin_dir)
            assert isinstance(allocators["slurm"], cluster_allocators.SlurmAllocator)
            if os.name == "posix":
                assert "custom-site" in allocators
                assert any("cannot override built-in allocator" in e["error"] for e in errors)
            else:
                assert sorted(allocators) == ["k8s", "slurm"]
                assert errors == [{
                    "source": str(plugin_dir),
                    "error": "Local filesystem allocator plugins require POSIX owner-only permissions",
                }]

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode/symlink checks")
    def test_rejects_0644_0755_symlink_and_unsafe_ancestors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with self._safe_root(tmp_path) as root:
            base = root / "sec"
            base.mkdir(mode=0o700)
            os.chmod(base, 0o700)
            plugin_dir = base / "plugins"
            f644 = self._write_plugin(plugin_dir, "readable.py", "def register_allocators(): return {}\n", mode=0o644)

            # Explicit plugin_dir must NOT also pull env-var ERGORA_CLUSTER_ALLOCATOR_PLUGINS
            env_plugin = self._write_plugin(
                base / "env_only", "env_plug.py", "def register_allocators(): raise RuntimeError('should not load')\n"
            )
            monkeypatch.setenv(cluster_allocators.PLUGIN_FILES_ENV, str(env_plugin))

            allocators, errors = cluster_allocators.discover_allocators(include_plugins=True, plugin_dir=plugin_dir)
            assert sorted(allocators) == ["k8s", "slurm"]
            sources = {e["source"]: e["error"] for e in errors}
            assert "strictly owner-only" in sources[str(f644)]
            assert str(env_plugin) not in sources

            # Symlink ancestor directory must be rejected
            real_parent = base / "real_parent"
            self._write_plugin(real_parent / "plugins", "good.py", "def register_allocators(): return {}\n", mode=0o600)
            os.chmod(real_parent, 0o700)
            linked_parent = base / "linked_parent"
            linked_parent.symlink_to(real_parent)
            alloc2, err2 = cluster_allocators.discover_allocators(
                include_plugins=True, plugin_dir=linked_parent / "plugins"
            )
            assert sorted(alloc2) == ["k8s", "slurm"]
            assert any("symlink ancestor" in e["error"] for e in err2)

            # World-writable non-sticky ancestor directory must be rejected
            ww_parent = base / "world_writable"
            ww_parent.mkdir()
            self._write_plugin(ww_parent / "plugins", "good.py", "def register_allocators(): return {}\n", mode=0o600)
            os.chmod(ww_parent, 0o777)
            try:
                alloc3, err3 = cluster_allocators.discover_allocators(
                    include_plugins=True, plugin_dir=ww_parent / "plugins"
                )
                assert sorted(alloc3) == ["k8s", "slurm"]
                assert any("world-writable non-sticky ancestor" in e["error"] for e in err3)
            finally:
                os.chmod(ww_parent, 0o700)


def test_cluster_cli_rejects_duplicate_plugin_ids_without_observing_an_allocator(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ergora.interfaces import cli

    probes = []

    class FixtureAllocator(cluster_allocators.SlurmAllocator):
        def __init__(self, description: str) -> None:
            super().__init__(runner=lambda *_: pytest.fail("No external allocator command is expected"))
            self.description = description

        def probe(self) -> dict[str, Any]:
            probes.append(self.description)
            return {"available": True, "description": self.description}

    sources = {name: {"shared-site": FixtureAllocator(name)} for name in ("first", "second", "third")}
    sources["third"]["unique-site"] = FixtureAllocator("unique")
    entries = [SimpleNamespace(name=name, load=lambda mapping=mapping: mapping) for name, mapping in sources.items()]
    monkeypatch.setattr(cluster_allocators.importlib.metadata, "entry_points", lambda **_: entries)
    monkeypatch.delenv(cluster_allocators.PLUGIN_FILES_ENV, raising=False)
    monkeypatch.setenv(cluster_allocators.PLUGIN_DIR_ENV, str(tmp_path / "no-plugins"))

    command = ["--home", str(tmp_path / "state"), "ops", "cluster"]
    code = cli.main([*command, "probe", "shared-site", "--enable-plugins"])
    rejected = capsys.readouterr()
    assert code == 2, rejected.out
    assert "shared-site" in rejected.err and probes == []

    assert cli.main([*command, "list", "--enable-plugins"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [item["name"] for item in listed["allocators"]] == ["k8s", "slurm", "unique-site"]
    errors = listed["plugin_errors"]
    assert {error["source"] for error in errors} == {"entry_point:second", "entry_point:third"}
    assert all("Duplicate allocator name 'shared-site'" in error["error"] for error in errors)


class TestGitHubReadOnlyTool:
    def test_anonymous_public_read_and_403_rate_limit_over_real_loopback_http(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        mode = {"status": 200}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                assert "Authorization" not in self.headers
                if mode["status"] == 403:
                    self.send_response(403)
                    self.end_headers()
                    return
                server_port = getattr(self.server, "server_port", 0)
                base = f"http://127.0.0.1:{server_port}"
                if self.path == "/repos/inferiorMouse/Ergora":
                    body: dict[str, Any] = {
                        "id": 42,
                        "node_id": "R_ergora42",
                        "full_name": "inferiorMouse/Ergora",
                        "url": f"{base}/repos/inferiorMouse/Ergora",
                    }
                elif self.path == "/repos/inferiorMouse/Ergora/issues/7":
                    body = {
                        "id": 700,
                        "number": 7,
                        "title": "Public issue",
                        "body": "Read-only body",
                        "state": "open",
                        "labels": [{"name": "docs"}],
                        "html_url": "https://github.com/inferiorMouse/Ergora/issues/7",
                        "updated_at": "2026-12-02T00:00:00Z",
                    }
                elif self.path == "/repos/inferiorMouse/Ergora/git/ref/heads/main":
                    body = {
                        "ref": "refs/heads/main",
                        "url": f"{base}/repos/inferiorMouse/Ergora/git/refs/heads/main",
                        "object": {"type": "commit", "sha": "a" * 40},
                    }
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            # Default rejects custom loopback URL without explicit opt-in
            with pytest.raises(ValueError, match="Untrusted GitHub API URL"):
                build_readonly_binding("inferiorMouse/Ergora", api_url=f"http://127.0.0.1:{port}")

            # With opt-in and unset GITHUB_TOKEN, anonymous public read succeeds end-to-end
            binding = build_readonly_binding(
                "inferiorMouse/Ergora",
                api_url=f"http://127.0.0.1:{port}",
                allow_custom_api_url=True,
            )
            assert "token_env" not in binding
            tool = GitHubReadOnlyTool(binding)
            for forbidden in ("create_comment", "add_label", "mutate", "write", "post"):
                assert not hasattr(tool, forbidden)

            assert tool.diagnostics()["read_access_mode"] == "anonymous_public_read"
            assert tool.inspect_repository()["repository"]["native_id"] == 42
            assert tool.inspect_issue("7")["observation"]["issue"]["title"] == "Public issue"
            assert tool.inspect_branch_refs("main", "main")["refs"]["head"]["sha"] == "a" * 40

            # When anonymous request hits HTTP 403, actionable GITHUB_TOKEN hint is reached!
            mode["status"] = 403
            with pytest.raises(ValueError, match="GITHUB_TOKEN"):
                tool.inspect_repository()
        finally:
            server.shutdown()
            server.server_close()

    def test_refuses_sending_token_over_plaintext_http_or_untrusted_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_TOKEN", "dummy-nonsecret-test-value")
        with pytest.raises(ValueError, match="Untrusted GitHub API URL"):
            build_readonly_binding("inferiorMouse/Ergora", api_url="https://attacker.example.com")
        with pytest.raises(ValueError, match="plaintext http://"):
            build_readonly_binding(
                "inferiorMouse/Ergora",
                api_url="http://127.0.0.1:9999",
                allow_custom_api_url=True,
            )
        # Direct GitHubReadOnlyTool construction must also reject plaintext http + token_env and malformed URLs
        with pytest.raises(ValueError, match="plaintext http://"):
            GitHubReadOnlyTool(
                {
                    "tool": "github",
                    "project": "inferiorMouse/Ergora",
                    "api_url": "http://127.0.0.1:9999",
                    "token_env": "GITHUB_TOKEN",
                }
            )
        with pytest.raises(ValueError, match="Invalid port"):
            build_readonly_binding(
                "inferiorMouse/Ergora",
                api_url="https://github.enterprise.example:99999",
                allow_custom_api_url=True,
            )
        with pytest.raises(ValueError, match="embedded credentials"):
            build_readonly_binding(
                "inferiorMouse/Ergora",
                api_url="https://:@api.github.com",
            )
        # Enterprise HTTPS with explicit opt-in is permitted
        ghe = build_readonly_binding(
            "org/repo",
            api_url="https://github.enterprise.example/api/v3",
            allow_custom_api_url=True,
        )
        assert ghe["token_env"] == DEFAULT_GITHUB_TOKEN_ENV

    def test_rejects_malformed_repo_branch_and_non_github_binding(self) -> None:
        with pytest.raises(ValueError, match="Invalid GitHub repository slug"):
            build_readonly_binding("../evil")
        with pytest.raises(ValueError, match="validated 'github'"):
            GitHubReadOnlyTool({"tool": "gitlab", "project": "a/b"})
        binding = build_readonly_binding("inferiorMouse/Ergora", token_env=None)
        tool = GitHubReadOnlyTool(binding)
        with pytest.raises(ValueError, match="Invalid Git branch name"):
            tool.inspect_branch_refs("--upload-pack=evil")

    @pytest.mark.parametrize(
        "bad_api_url",
        [
            " https://api.github.com",
            "https://api.github.com ",
            "\thttps://api.github.com",
            "https://api.github.com\t",
            "\nhttps://api.github.com",
            "https://api.github.com\r\n",
            "https://api.github.com\r\nX-Hdr: 1",
            "https://api.github.com/a b",
            "https://api.github.com\u00a0",
            "https://api.github.com\x00",
            "https://api.github.com\x07",
            "\x07https://api.github.com",
            "https://api.github.com\x1f",
            "https://api.github.com\x7f",
            "https://api.github.com\x80",
            "https://api.github.com\x85",
            "https://api.github.com\x9f",
            "   ",
        ],
    )
    def test_rejects_raw_whitespace_and_control_characters_in_api_url(self, bad_api_url: str) -> None:
        with pytest.raises(ValueError, match="forbidden whitespace or control characters"):
            build_readonly_binding(
                "inferiorMouse/Ergora",
                api_url=bad_api_url,
                token_env=None,
                allow_custom_api_url=True,
            )
        with pytest.raises(ValueError, match="forbidden whitespace or control characters"):
            GitHubReadOnlyTool(
                {
                    "tool": "github",
                    "project": "inferiorMouse/Ergora",
                    "api_url": bad_api_url,
                }
            )

    def test_rejects_empty_api_url_and_preserves_valid_api_url_normalization(self) -> None:
        with pytest.raises(ValueError, match="non-empty URL string"):
            build_readonly_binding("inferiorMouse/Ergora", api_url="", token_env=None)
        ghe = build_readonly_binding(
            "org/repo",
            api_url="https://github.enterprise.example/api/v3/",
            token_env=None,
            allow_custom_api_url=True,
        )
        assert ghe["api_url"] == "https://github.enterprise.example/api/v3"


def test_cluster_and_github_use_their_public_cli_groups(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    from ergora.interfaces import cli

    assert cli.main(["ops", "cluster", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["plugins_enabled"] is False
    assert [item["name"] for item in listed["allocators"]] == ["k8s", "slurm"]

    assert cli.main(["ops", "cluster", "list", "--plugin-dir", "/tmp"]) == 2
    assert "--enable-plugins" in capsys.readouterr().err

    assert cli.main(["tools", "remote-github", "diagnostics", "--repo", "inferiorMouse/Ergora"]) == 0
    diag = json.loads(capsys.readouterr().out)
    assert diag["mode"] == "read-only"
    assert diag["read_access_mode"] == "anonymous_public_read"
