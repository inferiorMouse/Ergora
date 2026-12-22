# Content identities and digest contracts

English · [简体中文](../../zh-CN/architecture/contracts/identities.md) · [Documentation](../../README.md)

## Identity algorithms

|Identity|Current implementation and encoding|Why another algorithm cannot replace it|
|---|---|---|
|Evaluation manifest|`improvement.evaluation.manifest_sha256`: `json.dumps(sort_keys=True, ensure_ascii=False, allow_nan=False)` then UTF-8 / SHA-256, retaining default spaces|Original `_sha` only gains a semantic name; old evaluation-suite digests and candidate evidence must remain|
|Canonical JSON|`identity.canonical_sha256` hashes compact UTF-8 JSON with sorted keys and unescaped Unicode. It rejects nonfinite numbers.|Original compilation, requests, profiles, approvals and receipts depend on this encoding. Evaluation manifests use different separators.|
|Skill directories|`storage.assets.digest_tree`: sorted relative paths; per-file content SHA and executable bits; file inventory retains original sorted JSON encoding then SHA-256|Script executable bits and content jointly form assets; hashing only SKILL.md or normalizing different newlines/bytes is insufficient|
|Static Agent packages|Shared `storage.assets.digest_tree` uses original Skill-directory algorithm, including agent.json and all ordinary attachments; file resources separately check original-byte SHA256, Skills complete directory digests|Exact ID/version points to a fixed package digest; JSON reencoding does not merge different packages, and resource readability is not permission/runtime evidence|
|Static Workflow packages/previews|Packages use original Skill-tree algorithm; previews use sorted UTF8, unescaped Unicode, compact JSON/SHA256, excluding their own preview_sha256|Includes exact root/all references, structural paths, graph/ports, complete static materials, source/assembly digests, permissions, explicit grants and limits; excludes future port values and is not a formal runtime manifest|
|Agent results / prompts / file artifacts|Original owners compute SHA over actual fixed bytes; results retain sorted JSON preserving Unicode|Actual content identities for different purposes, without unified “automatic normalization”|
|Offline backup manifests|`operations.backups.verify` computes SHA-256 of manifest.json original UTF-8 bytes; each file inventory records actual bytes, size and mode|Manifest identity binds this particular snapshot without rewriting referenced old Skill/evaluation/formal-evidence digests|
|Project registration and projections|The canonical SHA-256 binds the project ID, repository and normalized definition. The ownership marker records this digest and the control home.|Publication checks the original operation ID, intent digest and four projections in the journal. Registration status reports any differences in the current files separately.|
|Issue and PR/MR responses|SHA256 of complete original response bytes from one successful GET, without response reencoding. Issue observations retain `response.etag` and original `updated_at` separately; PR/MR `review_request` observations retain `review.number` and discard response headers, and `review.sources` validates them against `candidate-review-context.json`|Response whitespace/field-order changes also change SHA; observation time and configuration identity are separate. Content digests cannot imply task authorization, event deduplication or remote approval|

Fixed test vectors, both compiled/request/profile identities, Skill executable bits, and synthetic legacy states remain regression evidence. Test helpers use the public semantic digest names rather than private `_sha` calls, without changing any identity fixtures.
