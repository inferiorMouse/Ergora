"""Round-one council critics share factual inputs and backend-neutral advice."""

from datetime import UTC, datetime

from fixtures.git_support import init_git_repo

from ergora._paths import DATA_ROOT
from ergora.configuration import projects
from ergora.definitions import agents, workflows
from ergora.identity import canonical_sha256, sha256_bytes
from ergora.improvement import lessons, memory


def test_blind_council_filters_backend_specific_recall_before_both_critics(base):
    state, _, tmp = base
    repo = tmp / "repo"
    init_git_repo(repo, {"README.md": "Frozen."})
    projects.create(state, "demo", repo)
    presets = DATA_ROOT / "presets"
    council = workflows.inspect_bundle(presets / "workflows/ergora-design-council")["definition"]
    routes = {}
    for node in council["nodes"]:
        if ref := node.get("ref"):
            critic = agents.inspect_bundle(presets / "agents" / ref["id"])
            assert critic["digest"] == ref["digest"]
            routes[ref["id"]] = critic["definition"]["backend"]["tool"]
    assert routes == {"ergora-design-critic-composition": "codex",
                      "ergora-design-critic-reliability": "antigravity-cli"}

    scope = {"project": "demo", "repo_identity": "checkout", "commit": "a" * 40,
             "applicability": {"workflow": council["id"]}}
    for name, statement, facts in (("specific", "Codex only — prefer design A.", {"backend": "codex"}),
                                   ("shared", "Check the frozen ledger.", {})):
        digest = canonical_sha256(name)
        card = {"category": "failure_signature", "run_id": name, "evidence_sha256": digest,
                "statement": statement, "terminal_at": datetime.now(UTC).isoformat(),
                "repo_scope": {**scope, "applicability": {**scope["applicability"], **facts}}}
        memory.record_lesson_card(state, "demo", card, {"uri": f"runs/{name}", "revision": digest})
    recalled = lessons.recall_lessons(state, "demo", repo_scope=scope, backends=frozenset(routes.values()))
    assert "Codex only" in lessons.text_for_backend(recalled, "codex")
    assert "Codex only" not in lessons.text_for_backend(recalled, "antigravity-cli")

    common = lessons.neutral_premise_cards(recalled)
    assert common["text"] == lessons.text_for_backend(recalled) == lessons.text_for_backend(recalled, None)
    assert common["sha256"] == sha256_bytes(common["text"].encode())
    handle, = common["handles"]
    start, end = handle["text_span"]
    assert handle["backend"] is None and b"frozen ledger" in common["text"].encode()[start:end]
    assert "Codex only" in recalled["text"]
    supplied = {critic: lessons.text_for_backend(common, backend) for critic, backend in routes.items()}
    assert all("Codex only" not in text and "frozen ledger" in text for text in supplied.values())

    facts = {"objective": "Choose the design", "brief": "Compare both proposals", "constraints": ["read-only"],
             "inventory": {"commit": scope["commit"]}, "evidence_manifest": [{"uri": "measurements"}],
             "research_dossier": {"source_trust": "untrusted_external_evidence"}, "experiment_ledger": [{"round": 1}]}
    digests = {lessons.common_premise_digest({**facts, "brief": facts["brief"] + text}) for text in supplied.values()}
    assert digests == {canonical_sha256({**facts, "brief": facts["brief"] + common["text"]})}
    frozen = lessons.common_premise_digest(facts)
    assert frozen == lessons.common_premise_digest(dict(reversed(facts.items())))
    for field in facts:
        assert lessons.common_premise_digest({**facts, field: "changed"}) != frozen


def test_common_premise_binds_every_supplied_key_including_repository_and_grant():
    premise = {"repo_oid": "a" * 40, "grant_digest": "b" * 64, "neutral_cards_digest": "c" * 64,
               "extra": {"nested": [1, 2]}, "backend": "shared"}
    digest = lessons.common_premise_digest(premise)
    assert digest == canonical_sha256(premise)
    for key in premise:
        assert lessons.common_premise_digest({**premise, key: "changed"}) != digest
        assert lessons.common_premise_digest({k: v for k, v in premise.items() if k != key}) != digest
