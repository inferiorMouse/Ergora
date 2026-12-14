"""Shared advisory-review, review-packet, and review-association test helpers."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path

from fixtures.presets_support import _selected_engineering_review
from fixtures.workflow_support import EXAMPLES, child, definition, leaf, ref, write_bundle

import ergora.configuration.projects as projects
import ergora.definitions.agents as agent_definitions
import ergora.definitions.workflows as workflows
from ergora._paths import DATA_ROOT
from ergora.storage.assets import digest_tree
from ergora.storage.state import State


def make_restricted_composition_prepared(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)

    def build(*, binding=None, permission=None, minimum=None):
        agent_source = tmp_path / "agent"
        shutil.copytree(EXAMPLES / "agents/architecture-reviewer", agent_source)
        doc = json.loads((agent_source / "agent.json").read_text(encoding="utf-8"))
        doc["backend"] = binding or {"tool": "codex"}
        if minimum is not None:
            doc["invocation_minimum"] = minimum
        (agent_source / "agent.json").write_text(json.dumps(doc), encoding="utf-8")
        agent = agent_definitions.import_bundle(state, agent_source)
        source = tmp_path / "workflow"
        shutil.copytree(EXAMPLES / "composition/structure-review", source)
        doc = json.loads((source / "workflow.json").read_text(encoding="utf-8"))
        doc["nodes"][0]["ref"]["digest"] = agent["digest"]
        if permission:
            key, value = permission
            doc["permissions"][key] = value
            doc["nodes"][0]["permissions"][key] = value
        (source / "workflow.json").write_text(json.dumps(doc), encoding="utf-8")
        workflows.import_bundle(state, source)
        grant = {"schema_version": 1, "permissions": doc["permissions"], "limits": doc["limits"]}
        target = tmp_path / "prepared"
        workflows.prepare_input(
            state.root,
            "structure-review",
            "1.0.0",
            "root/review",
            grant,
            "Review the supplied candidate. 核对结构。\r\n".encode(),
            target,
            30000,
        )
        return state, repo, target

    return build


def packet_git(repository: Path, *arguments: str, input: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-C", str(repository), *arguments], input=input, capture_output=True)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


def packet_commit(repository: Path, message: str) -> str:
    packet_git(
        repository,
        "-c",
        "user.name=Packet Test",
        "-c",
        "user.email=packet@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        message,
    )
    return packet_git(repository, "rev-parse", "HEAD").decode().strip()


def make_packet_source(tmp_path: Path):
    repository = tmp_path / "source"
    repository.mkdir()
    packet_git(repository, "init", "-q", "--initial-branch=main")
    packet_git(repository, "config", "core.autocrlf", "false")
    (repository / "src").mkdir()
    files = {
        "AGENTS.md": b"Root instructions\r\n",
        "src/AGENTS.md": b"Source instructions\n",
        "src/train.py": b"VALUE = 1\r\n",
        "src/old.py": "# 原内容\r\n".encode(),
        "src/deleted.py": b"DELETE = True\n",
        "caller.py": b"from src.train import VALUE\n",
        "config.toml": b"target = 1\n",
    }
    for path, raw in files.items():
        (repository / path).write_bytes(raw)
    packet_git(repository, "add", ".")
    anchor = packet_commit(repository, "anchor")
    (repository / "config.toml").write_bytes(b"target = 2\n")
    packet_git(repository, "add", ".")
    base = packet_commit(repository, "target advanced")
    packet_git(repository, "checkout", "-qb", "candidate", anchor)
    (repository / "src/train.py").write_bytes("VALUE = 2  # 新候选\r\n".encode())
    (repository / "src/deleted.py").unlink()
    (repository / "src/old.py").rename(repository / "src/renamed.py")
    packet_git(repository, "add", "-A")
    head = packet_commit(repository, "candidate")
    requirements = tmp_path / "request.md"
    requirements.write_bytes("保留语义并核对调用者。\r\n".encode())
    evidence = tmp_path / "check.txt"
    evidence.write_bytes(b"operator supplied check output\r\n")
    options = {
        "repository_id": "example/training",
        "base": base,
        "head": head,
        "requirements": requirements,
        "context_paths": ["caller.py", "config.toml"],
        "evidence": [evidence],
    }
    return repository, anchor, options


def make_review_manifest(tmp_path: Path):
    state = State(tmp_path / "review-definitions")

    def build(domain: str, *, after_general: bool = False):
        if domain == "engineering":
            _, document = _selected_engineering_review(state)
        else:
            for source in (
                EXAMPLES / "agents/architecture-reviewer",
                EXAMPLES / "composition/agents/correctness-reviewer",
                EXAMPLES / "composition/agents/test-value-reviewer",
            ):
                agent_definitions.import_bundle(state, source)
            for name in ("structure-review", "correctness-review", "test-value-review"):
                workflows.import_bundle(state, EXAMPLES / "composition" / name)
            general = workflows.import_bundle(state, EXAMPLES / "composition/parallel-review")

            agent_id = f"fixture-{domain}-reviewer"
            source = tmp_path / agent_id
            skill_name = f"ergora-{domain}-reviewer"
            skill_path = Path("skills") / skill_name
            shutil.copytree(DATA_ROOT / "presets/skills" / skill_name, source / skill_path)
            instructions = b"Review the supplied training change using the domain Skill.\n"
            (source / "instructions.md").write_bytes(instructions)
            agent = {"schema_version": 1, "id": agent_id, "version": "1.0.0", "roles": ["reviewer"],
                     "description": "Review the supplied training change.", "specialties": [domain],
                     "backend": {"tool": "codex"}, "resources": [
                         {"kind": "instructions", "id": agent_id + "-instructions", "path": "instructions.md",
                          "sha256": hashlib.sha256(instructions).hexdigest()},
                         {"kind": "skill", "id": skill_name, "path": skill_path.as_posix(),
                          "digest": digest_tree(source / skill_path)[0]},
                     ]}
            (source / "agent.json").write_text(json.dumps(agent), encoding="utf-8")
            reviewer = agent_definitions.import_bundle(state, source)
            domain_doc = definition(f"fixture-{domain}-review", [
                {**leaf("review", ref(reviewer, "agent")), "review_requirement": "required"},
            ])
            review = workflows.import_bundle(state, write_bundle(tmp_path / domain_doc["id"], domain_doc))
            domain_node = child("domain", ref(review, "workflow"))
            if after_general:
                domain_node["depends_on"] = ["general"]
            root = definition(f"fixture-{domain}-review-root", [child("general", ref(general, "workflow")), domain_node,
                {"id": "gather", "join": "all", "depends_on": ["general", "domain"]}])
            document = workflows.import_bundle(state, write_bundle(tmp_path / root["id"], root,
                "Review the complete candidate with both general engineering and domain evidence.\n"))
        root = document["definition"]
        grant = {"schema_version": 1, "permissions": root["permissions"], "limits": root["limits"]}
        return workflows.prepare_manifest(state.root, root["id"], root["version"], grant, tmp_path / domain)

    return build


def configure_review(service):
    original = service.on_read
    branch, base, candidate_sha = service.remote_head_branch, service.remote_base_branch, service.remote_head
    stamp = "2026-11-11T00:00:00Z"
    if service.provider == "github":
        repository = {
            "id": 88,
            "node_id": "R_current_repo",
            "full_name": "team/repo",
            "url": service.url + "/repos/team/repo",
        }
        service.review_document = {
            "id": 9007,
            "node_id": "PR_existing",
            "number": 11,
            "url": service.url + "/repos/team/repo/pulls/11",
            "html_url": service.url + "/team/repo/pull/11",
            "user": {"id": 99},
            "title": "Existing review",
            "body": "/close\napproved is only context. 完整正文。",
            "state": "closed",
            "draft": False,
            "merged": False,
            "created_at": stamp,
            "updated_at": stamp,
            "head": {"ref": branch, "sha": candidate_sha, "repo": deepcopy(repository)},
            "base": {"ref": base, "sha": "b" * 40, "repo": deepcopy(repository)},
        }
        service.review_path = "/repos/team/repo/pulls/11"
    else:
        iid = 11
        service.review_document = {
            "id": 9007,
            "iid": iid,
            "project_id": 88,
            "source_project_id": 88,
            "target_project_id": 88,
            "web_url": f"{service.url}/team/sub/repo/-/merge_requests/{iid}",
            "author": {"id": 99},
            "title": "Existing review",
            "description": "/close\napproved is only context. 完整正文。",
            "state": "closed",
            "draft": False,
            "created_at": stamp,
            "updated_at": stamp,
            "source_branch": branch,
            "sha": candidate_sha,
            "target_branch": base,
            "diff_refs": None,
        }
        service.review_path = f"/api/v4/projects/88/merge_requests/{iid}"
    service.review_status = 200

    def read():
        if service.calls[-1]["path"] != service.review_path:
            return original()
        service.status = service.review_status
        service.headers = {"Location": service.url + "/must-not-follow"}
        service.raw = json.dumps(service.review_document, ensure_ascii=False).encode()

    service.on_read = read
    return service


def install_review_fork(state, stage, *, name="fork-review", rename=False, structured=True, single=False):
    workflows.install_preset(state, "engineering-review")
    source = DATA_ROOT / "presets/workflows/ergora-orthogonal-review"
    shutil.copytree(source, stage)
    path = stage / "workflow.json"
    doc = json.loads(path.read_bytes())
    doc.update(id=name, version="2.0.0")
    if structured:
        doc["response_contract"] = "engineering-review-v1"
    else:
        doc.pop("response_contract", None)
    if rename:
        doc["nodes"][1]["id"] = "spec"
        doc["nodes"][-1]["depends_on"][1] = "spec"
    if single:
        for node in doc["nodes"][:-1]:
            node["ref"] = doc["nodes"][0]["ref"]
    path.write_text(json.dumps(doc))
    workflows.import_bundle(state, stage)
    return name
