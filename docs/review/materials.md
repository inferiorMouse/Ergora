# Prepare and verify exact review material

English · [简体中文](../zh-CN/review/materials.md) · [Documentation](../README.md)

`ergora review` saves exact local Git changes as a complete, offline-readable packet. It can also read an explicit GitHub / GitLab PR / MR source and bind it to the same source packet. Material collection and review input preparation require no Agent login, project registration, database, or Temporal; actual model calls use the existing composition entry point. See [coverage, limitations, and further review](invoke-and-aggregate.md#coverage-limitations-and-further-review) for complete reports and the scope of remote comments.

## Optional offline checks

```sh
ergora review import-preflight --packet ./review-packet --sarif ./report.sarif --output ./preflight.json
ergora run start ./review.json --review-packet ./review-packet --preflight ./preflight.json \
  --review-tier full --leaf-skill root/correctness=ergora-security-review
```

Use a reviewer-only config. Repeat `--sarif` for SARIF 2.1.0 or `--checks` for JSON such as `{"checks":[{"check_id":"tests","status":"passed","executed":12}]}`. The importer reads up to 64 reports totaling 10 MB. It runs no scanner and follows no remote references. Keep the output outside the packet directory. Select `--subject head` for a repository view at the candidate head. Otherwise the subject defaults to the packet digest. Match `--review-scope verified-ci` to the review config when applicable.

The bundle binds packet, candidate, subject, scope and report hashes. The sorted summary includes omitted counts within 16,384 UTF-8 bytes. Missing reports increment `unavailable`. Imported reports are `operator_attestation` with `authority_effect: none`. Only independently verified fixed checks can certify coverage. Admission lists paths and reasons in `security_surface_touched`. The optional Skill is pinned only on explicit selection. For [paired review](invoke-and-aggregate.md#choose-the-engineering-review-tier), select `--review-tier small` and attach the Skill to `root/correctness-and-tests`.

## Navigate the frozen comparison

The summary's `diff_index` maps canonical changes to zero-based half-open UTF-8 byte ranges in the patch. A rename can share one range across two paths. If indexing is ambiguous, read the full patch. In Task MCP with workspace read access, use `read("packet/diff_base/src/model.py", start_line=20)` for the actual comparison point, `packet/base/` for the target tip and `read("packet/head/src/model.py", symbol="Model.step")` for the candidate. Missing or excluded files are unavailable. Each page is at most 65,536 bytes subject to the response limit. Symbol lookup is limited to 256 KiB and 512 declarations. Metadata and side reads earn no mandatory patch coverage.

## Prepare materials

First install a version containing this command using the [installation manual](../install/linux.md), and confirm `ergora review --help` is available. Python 3.11+ and Git 2.43+ are required, and the source repository must already contain all required local objects; this command does not fetch. Requirements and optional original check files must be NUL-free UTF-8 files; original line endings are preserved.

Save the original requirements as `request.md` in a persistent directory, describing goals, semantic invariants, and expected checks. Explicitly select callers, configuration, and local standards relevant to the actual changes; the command does not infer all dependencies. Below, `BASE_FULL_SHA` is the target branch commit and `HEAD_FULL_SHA` is the candidate commit. Both `prepare` and `plan` accept unambiguous hexadecimal abbreviations and record the full commit IDs. `--repository-id` is an operator-declared identity such as `github.com/org/project`; it is neither inferred from a remote nor authenticated.

```bash
ergora review prepare /path/to/project \
  --repository-id github.com/org/project \
  --base BASE_FULL_SHA --head HEAD_FULL_SHA \
  --requirements ./request.md \
  --context src/caller.py --context config/training.toml \
  --evidence ./baseline-check.txt --evidence ./candidate-check.txt \
  --directory ./reviews/candidate-01 > ./reviews-receipt.json
```

`--context` and `--evidence` can be repeated or omitted. Context must be an **exact regular file** relative to the repository, present in at least one of base, the comparison starting point, or head; directory selection is unsupported. The packet reads changes and context from all three commits. Only ancestor `AGENTS.md` files present as regular files in those trees enter the 500-path scope. Use `plan` or `compaction-index` to split larger reviews. Worktree, index, and untracked files are not collected; requirements and evidence are read from the explicit local files above and must not be mistaken for versions in Git.

By default, the unique merge-base is computed and saved as `diff_base`; `base` remains the original target branch tip and `head` remains the candidate. These three IDs can differ after divergence. Explicitly use `--comparison base` to compare two commits directly. Multiple merge-bases are not silently resolved by choosing one; without a common ancestor, the default fails, and direct comparison can be selected after checking requirements. The raw inventory uses `--no-renames` and retains both original blobs as a deletion and an addition. The textual diff uses bounded similarity detection (`--find-renames=50% -l1000`) to display renames.

stdout is a receipt, and the material directory contains only `packet.json`. `packet_sha256` is this file's **byte digest**; provide it through another trusted channel when sharing. The directory must be new; even an existing empty directory is not overwritten. New heads / selections / requirements belong in a new packet; old packets remain unchanged.

## Audit one revision

```bash
ergora review repo-health --repo PROJECT_DIR --rev HEAD --out audit --json
```

For a milestone review, resolve a local ref or commit once (default `HEAD`). The command reads tracked Git objects offline. It prints a short report by default. Use `--json` for the deterministic summary, at most 64 KiB. Optional `--out` publishes a new directory atomically. If tables exceed the summary budget, verify `details.json` against the SHA-256 in `repo-health.json`. Details are limited to 32 MiB. Check `counts` for totals even when `truncated` is true. Attach the summary to a review of the same revision. All observations have `authority_effect` set to `none`.

The inventory covers every tracked path. Python analysis includes tests and reads regular `.py` files up to 1 MiB each and 128 MiB total. Each syntax tree is limited to 250,000 nodes and depth 256. Paths escape literal backslashes and invalid UTF-8 bytes. Inspect `coverage` for skipped files.

Runtime components include lazy imports and exclude only recognized positive `TYPE_CHECKING` branches. The edge table records both runtime and type-only imports. Static AST analysis checks lexical bindings. It recognizes canonical spellings and aliases imported unconditionally earlier in the module or an enclosing function body. A conflicting binding in any scope disqualifies the name throughout the file. Aliases subject to class name mangling, such as `__check`, also keep their runtime edges.

The analyzer keeps all such edges in a file if it finds a wildcard import or a direct assignment to or deletion of a `TYPE_CHECKING` attribute. When a first-party `typing.py` or `typing/__init__.py` under the repository root or `src/` shadows the standard library, the entire revision retains these edges. Runtime reflection and monkeypatching via `setattr`, `vars`, `sys.modules` or `exec` are outside static AST analysis. [R6 source checks, 448 passed](../delivery/foundation-hardening.md#offline-review-plans)

Directory projections separate `__main__.py` launchers. Fan counts use distinct runtime neighbors. Directory SLOC counts direct modules. Static resolution can miss dynamic imports and ambiguous names.

Inspect modules below 35 or above 600 source lines, fixed tuple parameters of at least three elements and direct unpacks in the first five statements. A matching tuple literal at a call site ranks an unpack higher. Check named tuples, forwarding functions and operational call sites manually before suggesting changes.

Add `--churn-days 90` to include history. The window ends at the revision's commit timestamp. One traversal scores up to 4,096 commits with 16 MiB output and a 60-second timeout. Check `coverage.churn` and `coverage.limitations` for incomplete history. Each commit counts once per current path, without following renames. Python priority multiplies touches by one plus the maximum function branch count. Size is separate. Other paths report touches and bytes only.

## Plan a large review

For a development workspace with `inputs.extra.review_base`, Autopilot checks the committed range through the starting HEAD before dispatch. Human status shows warning or binding limit breaches and suggests a writer Skill when available. Use `ergora review compaction-index --repo PROJECT_DIR --base BASE_OID --head HEAD_OID --json` to inspect Python callers, clones and wrappers before splitting the diff.

For compaction in `dev-loop` or `troubleshoot-loop`, add both `--leaf-skill root/develop=ergora-mr-compaction` and `--leaf-skill root/review=ergora-mr-compaction` to `ergora run start`. The index is advisory. Verify callers before deletion and have the independent reviewer check that surviving tests catch the original faults. [Best practices](../operations/best-practices.md)

When a complete packet exceeds its limits, choose a local commit range and a new directory. The `plan` command accepts `--output-dir` as an alias for `--directory`.

```bash
ergora review plan PROJECT_DIR --repository-id PROJECT \
  --base BASE_OID --head HEAD_OID --comparison merge-base \
  --directory review-plan --target-loc 1500 --max-loc 2500 \
  --max-diff-bytes 150000 --max-files 20 --emit-slices
```

The example shows the default limits. Use `--comparison base` for a direct comparison. `plan.json` counts each change once, including both names of a rename. It packs changed Python dependencies and shared configuration first, keeps cycles together and favors nearby files and test pairs. Check `oversize_indivisible` and `exceeded_limits` for files or cycles that cannot fit. The planner accepts up to 20,000 changes and 128 MiB of combined Git output. When Git skips exhaustive rename detection, `limitations` includes `rename_detection_truncated`. Unmatched deletions and additions remain separate inventory entries.

Interactive `plan` and `compaction-index` resolve local refs such as `HEAD` to full commit IDs. Ambiguous refs fail. Frozen `prepare` accepts only hexadecimal IDs and unique hexadecimal prefixes. Both tools apply the [audit rules](#audit-one-revision) to exclude only recognized positive `TYPE_CHECKING` branches and retain their `else` branches. For oversized cycles, inspect up to 100 sorted `cycle_edges` for module or class imports (`top_level`) and function imports (`lazy`).

Each plan and interface index file is limited to 128 MiB. `interface_index.json` lists paths and public Python declarations at head. Its `api_changes` compares public top-level signatures at `diff_base` and `head`. A changed signature appears as a removal and an addition. Variables compare by name only. Each side allows 32 MiB total and 256 KiB per file. Inspect `api_skipped` and unresolved imports. Each proposed slice needs its own build and tests.

`--emit-slices` adds `slices/*.json` and exact `.patch` files. Check `patch_sha256` and `evidence_attachable` before supplying a NUL-free UTF-8 patch with `--evidence-file` and `--repo-view HEAD_OID`. The flag checks a 4 MiB per-file budget. The selected workflow can impose tighter limits. A slice provides partial review evidence only.

Pass a packet directory or its `packet.json` to `ergora review hotspots`. The `test_hygiene` advisory flags changed tests spanning at least 100 lines including new single-use helpers, nested helpers, literal private patches, imported private calls, broad or catch-all `pytest.raises` checks and missing visible assertions. Compare changed literal parameter rows (`param_rows`) with newly defined tests (`new_defs`). Each category can point to up to three locations.

`prepare`, `inspect` and `collect` return the advisory in their summaries. Autopilot projects it to non-blind reviewers when attachment policy permits and records committed round changes under `change_metrics.round.test_hygiene`. The field carries `"authority_effect": "none"`. Packet bytes, source-bound review tasks, budget decisions and acceptance criteria stay unchanged.

Packet summaries, `hotspots` and workspace capture select up to 64 changed Python test paths. Missing blobs and files over 512 KiB leave slots open for later paths. Both endpoints count against 2 MiB per advisory, even for shared blobs. Content edits precede mode changes. Directories take turns alphabetically. Within a directory, higher churn comes first, then new files, larger head files and path order. The AST limits are 80,000 nodes for tests and 50,000 for production.

Check `status`, `skip_counts`, `omitted_examples` and `truncated` before interpreting a count. Each reason has up to five sanitized examples. Within 2,048 bytes, `hotspots` reserves test coverage before ranking entries and adds test examples as space permits. At smaller limits, the coverage status remains visible. Python files beyond the 200-file limit appear in the skip count. Reviewers omit packet hints if the captured workspace candidate differs from the packet head.

Read `coverage` in `plan.json`, the compaction index and the repository audit, and the same fields in `test_hygiene`. The Python scope differs by report. The plan measures changed head modules. The audit measures the whole revision. The index separates whole-head coverage from changed base sources in `coverage.base`. It reports `partial` when base omissions limit an otherwise successful scan.

`ok` means analysis completed on applicable inputs. `not-applicable` means no matching paths. `partial` indicates gaps in a completed analysis. With no successful analysis, limits or unsupported test material give `unavailable` and invalid sources give `error`. Display truncation is independent. Recognized non-Python tests count once in `unsupported_paths` and `omitted_paths` of the test advisory. Bounded Rust probes check changed files for attributes such as `#[cfg(test)]`, `#[test]` and `#[tokio::test]`. Inline tests leave production line accounting unchanged. Inspect `non_python_code_paths` for other possible inline tests.

Calls to same-file helpers and fixture callbacks count as visible checks only when they lead to an assertion. An empty local helper named `assert_valid` or a recursive cycle alone provides no check.

`ergora review compaction-index` reports `changed_python_files` and `non_python_changed_files`. A rename counts once as Python if either endpoint is Python. With no Python changes, it skips the repository scan. Otherwise the `python-only` scan covers the head and changed base sources, up to 1 MiB per file and 128 MiB per side. Check `limitations` for skip counts and sample paths by reason and `stats.skipped_python_files` for the total. Unreadable base definitions have `unknown_base` provenance. Skipped files may contain callers, so verify candidates before removal.

In `symbols`, `caller_count` counts distinct caller files across analyzed sources. The `test_caller_count` and `external_caller_count` subsets can overlap. The sorted `callers` and `test_callers` samples share three slots. Check `callers_truncated` for omissions. Both `cross_slice_callers` and `dynamic_entrypoint_warnings` reference `symbols` by zero-based `symbol_index`. Cross-slice `caller_files` has its own three-path sample and truncation flag.

The index reports clone clusters anchored to changed files in affected packages. Each `clone_clusters` entry has one `scope`. Use `prod` for non-test occurrences, `test_only` for tests and `mixed` for both. Unchanged peers contribute to the scope. Tests stay out of `dead_candidates`.

Run `ergora review compaction-index --repo PROJECT_DIR --base BASE_OID --head HEAD --out review-index`. In `compaction-index.json`, prioritize `added_in_diff` and `orphaned_by_diff` candidates. The latter lost their last visible production reference in changed or deleted files. Check `modified_in_diff` separately and leave `preexisting_base` debt outside the change. Verify simple-name matches manually, especially `generic_name_collision`, overrides and `dynamic_test_only` hooks.

The index uses Git hunks for `test_hygiene`, including uncaptured raises, three-statement or longer raises blocks and `not hasattr`. It groups duplicate fake classes across changed test files. `near_clone_clusters` matches normalized 80-token windows in changed Python files, up to two million tokens, 256 groups and 32 examples per group. Check `near_clones_truncated`. For new fields, `zero_config_activation` means no visible non-default setting in Python config or recipe paths. Reads and same-name forwarding count as references. These hints cannot establish runtime behavior.

## Cross-slice audit

For a two-slice plan, retain the receipt’s `plan_sha256` and compare it through an independent channel when sharing. Preparation works with or without `--emit-slices`.

```bash
ergora review prepare PROJECT_DIR --from-plan review-plan --slice s0001 \
  --requirements request.md --directory packet-1 > receipt-1.json
ergora review prepare PROJECT_DIR --from-plan review-plan --slice s0002 \
  --requirements request.md --directory packet-2 > receipt-2.json
```

Supply `--from-plan` and `--slice` together. Preparation checks `plan.sha256`, the inventory, interface index and any emitted slice files, then reproduces the partition from local Git commits. Optional `--repository-id`, `--base`, `--head` and `--comparison` must match. By default each preparation repeats static analysis of the full diff. To reuse that analysis across many slices, supply `--plan-sha256 PLAN_SHA256` from the independently retained receipt. Preparation still checks the local Git inventory and selected patch.

Only the selected files and patch count as primary changes. Existing packet limits still apply to explicit context and ancestor instructions. If Git attributes suppress a UTF-8 diff, the packet supplies readable hunks with `text_diff_sha256` and retains the original planned `patch_sha256`.

Read the packet’s `slice` metadata for the path owners, cross-slice edges and signature changes. Each sample gets about 16 KiB and reports `omitted`. The shared `preflight.aggregate` retains whole-diff line counts, categories, Python coverage and security surface counts. Reports from `import-preflight` remain separately bound to their original packets. Reviewers need read access to the sources represented in the map.

[Aggregate the engineering review](invoke-and-aggregate.md#aggregate-a-complete-multi-branch-review) for each packet into `report-1.json` and `report-2.json`. A report exports `slice_result` only when every branch completes under the engineering contract. Branch limitations become `boundary_notes`. Extract the results with `jq`.

```bash
jq -e '.slice_result' report-1.json > result-1.json
jq -e '.slice_result' report-2.json > result-2.json
ergora review bundle-slices --plan review-plan --slice-result result-1.json \
  --slice-result result-2.json --output audit
```

For an operator-supplied result, copy the prepare receipt’s `slice_binding` object and add two fields at the same level, an array of engineering `findings` and a string array named `boundary_notes`. Both may be empty. Supply one result per reviewed slice with a distinct packet digest. Each result can be up to 10 MB, with a 128 MiB combined limit. The bundler checks plan, base, diff base, head, slice and patch identities and retains packet and result hashes. Verify original receipts and reviewer provenance separately.

`bundle.sha256` covers the exact canonical `bundle.json` bytes. Read `bundle.md` for a short overview. Identical findings and notes list all contributing slices. Check `coverage.missing`. The `complete` flag measures submitted results only and grants no approval. Bundling makes no model calls. Give both files and authorized commit history to an independent reviewer. With [evidence-report](evidence-reports.md), attach `--leaf-skill root/author=ergora-subsystem-audit` to check contracts, lifecycles and migrations across modules and commits.

## Verify and read offline

Copy the entire material directory to another machine with Ergora installed to run the following without the source repository, Git command, model service, or control state:

```bash
ergora review inspect ./reviews/candidate-01 --sha256 PACKET_SHA256
ergora review inspect ./reviews/candidate-01 --full --sha256 PACKET_SHA256 > ./review-material.json
```

Both views check the entire directory. A packet contains only `packet.json`. A collected source contains `source.json` and `material/`. Mixed layouts fail. Supply the digest of the outer file with `--sha256`.

`inspect` outputs commit identities, file count, explicit context, and coverage boundaries. Use `--full` to return the same digest and the complete packet. The application's JSON Schema is `data/schemas/local-review-packet.json`. Text and Git blobs are content-addressed without duplicate copies of identical content; `base / diff_base / head` in `source` reference the complete `blobs` table through `git_object`. `requirements`, each `evidence`, the diff, and every blob retain SHA256 values; blobs also verify Git IDs for the repository's object format.

Verification checks content digests, source references, and consistency between changes and selected before / after files. It proves the received bytes are internally consistent; an independent whole-packet digest also checks that this is the same packet. It does not prove repository provenance, commit ancestry, collector identity, that no repository paths were withheld, or that all callers were selected. The diff body digest detects byte changes without corresponding digest updates; this command does not replay Git diff offline or use the body digest to prove the diff's actual relationship to tree members. Identical commit labels must have identical file tables, but source-path membership in commits remains bound by the original collection and independent whole-packet digest. An internally consistent file without an independent digest can be recreated and does not authenticate provenance.

## Collect an external PR / MR

Save an explicit source binding as `tracker.json`, for example this GitHub configuration. For GitLab, use `"tool": "gitlab"` and the complete namespace/project; optional `api_url` can point to `https://host/api/v4` on a self-hosted instance. Set `token_env` only to the name of a credential variable already present in the runtime environment; public sources can omit it. Credentials are not written into materials.

```json
{"tool": "github", "project": "org/project", "token_env": "GITHUB_TOKEN"}
```

```bash
ergora review collect /path/to/project \
  --binding ./tracker.json --number 42 \
  --requirements ./request.md \
  --context src/caller.py --context config/training.toml \
  --evidence ./candidate-check.txt \
  --directory ./reviews/pr-42-observation-01 > ./source-receipt.json

ergora review inspect ./reviews/pr-42-observation-01 --sha256 SOURCE_SHA256
ergora review inspect ./reviews/pr-42-observation-01 --full \
  --sha256 SOURCE_SHA256 > ./complete-review-source.json
```

`--number` is the PR number in this GitHub repository or MR iid in this GitLab project. Collection performs two platform GETs (repository metadata and the selected PR / MR), preserving normalized native observations, complete body, actual native ID, original response digests, and observation time. It does not search lists, query the current branch, read platform diffs / all comments, or fetch CI logs automatically. Source still comes from a local Git repository already containing the required objects; a worktree with the same name cannot replace complete objects. The operator must explicitly obtain missing objects before collecting again.

GitHub uses the response's base / head SHAs to compute the unique merge-base; the initial version rejects merged GitHub PRs because the current base cannot reliably reconstruct the historical comparison before merging. GitLab uses `diff_refs.start_sha` as the target commit, checks that its head matches the original `sha`, and that the local unique merge-base equals `diff_refs.base_sha`. Missing diff_refs or inconsistent observations are rejected without automatic retries or combining fields observed at different times. The initial version supports only same-repository endpoints on both platforms; forks or deleted source repositories fail visibly.

The directory contains `source.json` and `material/packet.json`. Receipt field `source_sha256` is the source envelope's byte digest; the envelope fixes the original local packet with `packet_sha256`. `inspect --full` verifies both digest layers, source / native repository ID / request address / exact comparison relationships, and returns both complete layers. The local packet's repository id is `native-repository-sha256:` followed by the SHA256 of canonical JSON containing source and native repository identity; the complete identity remains in the source envelope. Valid long platform addresses / project paths are not truncated, and ownership is not inferred from a local remote. You can separately read the `material` subdirectory using `ergora review inspect`, supplying the receipt's `packet_sha256`.

Use a new directory for a new head or requirements; old observations remain unchanged. Share the entire source directory and an independently obtained `source_sha256`; reading requires no Git, credentials, network, State, or SDK. Source metadata and PR / MR are sequential observations, not an atomic snapshot across requests. Missing local objects / source capacity / unsupported file rules are as above; the complete source envelope has a separate 2,000,000B limit. Source GET response digests are observation receipts from collection; the packet does not store all raw HTTP responses or reauthenticate them offline. Offline consistency does not prove platform provenance, current head, the target local repository's remote ownership, or the authenticity of original checks. It has no formal candidate / approval effect.

Continue: [Invoke and aggregate frozen reviewers](invoke-and-aggregate.md) · [Review pretraining and posttraining code](training.md).
