# Observe and write back an exact candidate

English · [简体中文](../zh-CN/projects/candidate-actions.md) · [Documentation](../README.md)

## Post an issue comment for an exported candidate

Use the exact task, run, commit and export intent recorded by the installation that produced the candidate. Keep these original receipts when observing or writing back to a tracker.

```bash
ergora project show PROJECT --raw
ergora project issue writeback-prepare PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA
# Check the complete returned intent: source, actor_id, original task/run/candidate/export, body and intent_sha256.
ergora project issue writeback-send PROJECT INTENT_SHA --revision REVISION --confirm
ergora project issue writeback-status PROJECT INTENT_SHA
```

prepare only reads identities and saves locally; it does not post a comment. send posts only the saved body and cannot rewrite it at send time. The fixed body includes the candidate and local export branch, does not copy issue instructions, and does not claim a remote branch or merge is complete. A source/task/run/candidate operation has only one intent. Preparing again returns the original record; a new request ID cannot bypass it. After unrelated Agent configuration revisions, you may use the current revision, but the original tracker binding, source and export identity must remain unchanged. Changes to the binding or sending account reject unsent intents. If the project revision changes during sending, the final confirmation cannot be saved and the original attempt remains unknown; sending again with a new revision does not resend it.

`acknowledged` means the body, author and native target in the complete 201 response to the single POST were checked and the result was saved successfully. send returns exit code 0 only in this state; HTTP callers must also check the business status. `prepared` means no attempt has been saved yet. The attempt is committed before POST. Any subsequent lost/incomplete response or interruption leaves `unknown`, including the interruption window in which nothing may yet have been sent; another send does not resend it. status reads locally and does not access the tracker.

If the remote result is unknown, explicitly observe a current comment or one list page:

```bash
ergora project issue writeback-observe PROJECT INTENT_SHA --comment-id COMMENT_ID
ergora project issue writeback-observe PROJECT INTENT_SHA --page 1
```

Each list page contains at most 100 entries. Continue manually using the returned `next_page`, at most one page per call. Matching the marker, complete body and author establishes only currently visible facts. Copying, editing, deletion or an empty page cannot prove that the original request succeeded or was never sent. Observation does not promote unknown to acknowledged, alter old receipts or open a retry slot. If manual handling is needed, check remote facts first and retain the original unknown record; do not create another task to disguise a retry of the same request.

CLI and HTTP share the same use cases. POST retains Origin and `X-Ergora-Request: 1` protection:

|Operation|HTTP endpoint/body|
|---|---|
|Prepare|`POST /api/projects/PROJECT/issue-writebacks`, `{"revision":2,"task_id":"TASK","run_id":"RUN_ID","candidate_sha":"…"}`|
|Offline status|`GET /api/projects/PROJECT/issue-writebacks/INTENT_SHA`|
|Send|`POST .../issue-writebacks/INTENT_SHA/send`, `{"revision":2,"confirm":true}`|
|Observe|`POST .../issue-writebacks/INTENT_SHA/observe`, `{"comment_id":"71"}` or `{"page":1}`|

Each HTTP request has a 20-second socket I/O timeout and a 1 MiB complete-response limit, with no redirects or automatic write retry. prepare and send also each read actor and target identities, so the total operation may exceed 20 seconds. GitLab supports ordinary issue notes; successful responses must explicitly contain boolean `system` and `internal` fields, and incompatible responses leave unknown. Validate compatibility with actual service versions/proxies in your own test project. Intents, attempts, receipts and observations are included in the existing control-plane offline backup; save Development Task and export directories separately. This entry creates only one neutral comment. GitHub labels are covered next; PR/MR and dedicated issue pages are delivered in later slices.

## Add a GitHub label for an exported candidate

After the same original source task is exported, you can separately prepare one label that already exists in the repository. First create a suitable ordinary label, such as `candidate-exported`, in your own GitHub project, and give the tracker's external `token_env` account the corresponding read/label-write permissions. Preparation only reads and saves; it sends no mutation. The presence of credentials or a readable actor does not establish label-write permission.

```bash
ergora project issue writeback-label-prepare PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA --label-name candidate-exported
# Check the returned label_name, native_target, complete operation and intent_sha256, then confirm this digest.
ergora project issue writeback-send PROJECT INTENT_SHA --revision REVISION --confirm
ergora project issue writeback-status PROJECT INTENT_SHA
ergora project issue writeback-observe PROJECT INTENT_SHA
# For the next page, explicitly use the preceding page_info.end_cursor; fetch only one page at a time.
ergora project issue writeback-observe PROJECT INTENT_SHA --cursor OPAQUE_CURSOR
```

The original REST reads map the frozen issue number/native ID, repository and label to GraphQL IDs returned by the service. Sending includes only one `labelIds` and the original `labelableId`: it does not write by name, create a label, send the complete label set, or remove/replace other labels. Names containing spaces, commas, quotation marks or Unicode are saved unchanged without splitting or normalization. GitHub.com uses same-origin `/graphql`; Enterprise REST `/api/v3` maps to same-origin `/api/graphql`. Unknown paths or incompatible schemas/permissions fail visibly without falling back to name-based REST writes. This path derivation does not establish testing of arbitrary Enterprise versions.

Each source/creation/run/exported candidate has only one label-addition slot. The operand is frozen at first preparation. Preparing the same name again returns the original intent; changing the name is rejected and cannot bypass an existing attempt. Label and comment actions each have their own original intent and share the same persistent lifecycle. Before sending, recheck the original task/export, current actor, binding and native target. Rename, deletion/recreation or binding changes reject unsent intents. For unrelated Agent revisions, you may provide the current revision; saving the result still checks the same original attempt and current expected revision. Preflight is not server-side CAS; target metadata may change after reading.

`acknowledged` requires the complete original 200 response to the single mutation, no GraphQL errors, matching echoed values and original Issue/repository, **the one page selected in the original response actually containing the original label ID, name and owning repository**, and a saved result. `clientMutationId` checks only the echo; it is not a server-side idempotency key. If the target is absent from the first 100 entries, data is nullable/partial, data and errors coexist, the response is lost/truncated or saving the result fails, the state remains `unknown`. Once an attempt is saved, it is not resent. A target match in the original response can confirm it without paging through other labels; it does not establish that this operation added the label for the first time.

observe uses a read-only GraphQL query to read one page of the current original Issue. `membership_in_page` describes only `present` or `not_seen` on that page; not seeing a label does not establish its absence. Even a unique current match, manual removal or an empty query page neither confirms nor resends the original attempt. `--comment-id` and nondefault `--page` apply to comments, not labels; label pagination uses an opaque cursor.

The HTTP preparation endpoint is `POST /api/projects/PROJECT/issue-label-writebacks`. Its body contains comment prepare's `revision/task_id/run_id/candidate_sha` plus `label_name`. status/send/observe use the shared `issue-writebacks/INTENT_SHA` endpoints from the preceding section; label observe takes `{}` or `{"cursor":"…"}`. Same-origin and `X-Ergora-Request: 1` requirements still apply. Label prepare and the first send each read the actor plus the issue/repository/label. After the first send's reads, there is at most one mutation. status is offline; observe reads the actor and makes one query, with no background scan. Each request retains the 1 MiB complete-response limit and 20-second socket I/O timeout; the total wall time is not guaranteed to be 20 seconds.

GitLab label actions are explicitly unsupported at present; ordinary issue comments are available. Without a complete target-deployment/response contract and concurrency guarantees for scoped rename, the tool does not automatically substitute `add_labels`. Label operations may trigger platform events, notifications and external automation; silence is not guaranteed. Labels grant no approval authority and do not establish remote publication, merging or issue completion. Validate actual service versions and account write permissions in your own test project; default acceptance uses loopback fixtures only.

## Check the candidate and current remote branches

After exporting the original source task, you can read the current head and base branches in the original source repository. The head name is fixed to the original export branch; specify base explicitly. The tool does not infer the original task baseline from the current default branch.

```bash
ergora project issue candidate-observe PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA --base-branch main
```

The output lists the original export receipt, current local ref/complete candidate and base commits, and the remote repository's native ID and two exact refs separately. Under `comparisons`, `local_export_ref_matches_candidate`, `head_matches_candidate` and `base_matches_task_base` represent these three comparisons. If the current local branch has moved or remote base has advanced, the original receipt and frozen base remain unchanged and the comparison returns false. If the local branch was deleted, its local comparison is null. If a remote ref returns 404, its comparison is null and `resolution` is `not_found_or_not_visible`. A 404 cannot distinguish nonexistence from lack of visibility and cannot authorize automatic creation.

Local Git reads use the original Linux/WSL2 formal execution environment. This entry requires Git 2.43 or newer and enforces `GIT_NO_LAZY_FETCH=1` and `GIT_NO_REPLACE_OBJECTS=1`; unknown/older versions are rejected explicitly. The original task, submission, export record and original candidate/base commit objects must still exist; replacement objects from `refs/replace` cannot pass the checks. Reading does not require Temporal online. Missing promisor objects fail directly without implicitly fetching objects, updating refs or releasing claims. These read-only options do not affect the original explicit export fetch. GitHub reads the repository and exact refs through singular `git/ref/heads/...`; GitLab reads the project's native ID first, then two branches by numeric ID, fully encoding branch names containing slashes. All three platform requests are GETs, without redirects or retries, each with a 1 MiB complete-response limit and 20-second socket I/O timeout. The combined wall time of three reads and local operations is not guaranteed to be 20 seconds. Changes to the original source binding are rejected; unrelated Agent settings can use the current revision. If the project revision changes during reading, the operation refuses to return results for the old selection. Observations are not persisted.

These are current facts obtained separately. They cannot detect ABA between reads or prove who pushed, whether an original attempt succeeded, or whether head/base were unchanged at execution time. The repository native ID is the identity read now under the original source namespace; the original issue snapshot did not freeze the repository native ID at creation. This observation cannot rule out history such as namespace deletion and reuse. The target is not changed based on local origin or a returned URL. Repository responses retain only necessary allowlisted fields and do not return temporary clone tokens.

The HTTP endpoint for the same query is `POST /api/projects/PROJECT/candidate-observations`, with body `revision/task_id/run_id/candidate_sha/base_branch`; same-origin and `X-Ergora-Request: 1` are still required. POST is a local query entry here; the provider receives only GETs. The command does not push branches, create/link PRs/MRs, write comments/labels, approve or merge. `execution_authorized` and `proves_original_attempt` are always false. After confirming equal current content, follow your project's publication and human review process.


## Link an existing PR/MR to the candidate

After creating a PR/MR on your own project platform, you can link its explicit repository PR number/project MR iid to the complete exported candidate of the original task. The first link requires the original local export ref, remote head ref and review head still to point to that candidate. The head name must be the original export branch, and the base name must be explicitly provided. Only the same source repository/project is supported; forks, other repositories, search-based guesses and arbitrary URLs are unsupported. The Linux/WSL2 Git checks from the preceding section apply, without requiring Temporal online.

```bash
ergora project issue review-link PROJECT TASK --revision REVISION --run-id RUN_ID --candidate-sha CANDIDATE_SHA --base-branch main --review-number 11 --reason 'This resource is used to review the original candidate'
ergora project issue review-link-show PROJECT SAVED_SHA256
```

The first returned `record` contains immutable `sha256` and `scope_sha256`, complete source/task/run/candidate/export identities, current repository and review native IDs, complete title/body, author/state/draft, and each read's digest and time. It saves `operator_asserted_review_context`, with `context_only=true`, `execution_authorized=false` and `proves_original_attempt=false`. It neither confirms original comment/label attempts, clears unknown, grants approval nor proves Ergora created the resource. The original issue native ID must also match the source snapshot. The original snapshot did not freeze the historical repository ID, so not all cases of namespace reuse can be excluded.

The original task base, current remote base tip and PR response's `base.sha` are retained separately. Saving is allowed if current base has advanced; `base_matches_task_base=false` does not rewrite the original baseline. GitLab's `diff_refs` may be null or empty, indicating that version information is not ready. A nonempty `base_sha` is the merge-base and `start_sha` is the target commit of that diff version; neither is the current target tip. `diff_version_head_matches_candidate` is projected separately as true/false/null without overriding the MR's `sha`. state/draft are saved as observed; closed or merged resources must still meet the current-ref requirements above.

An original candidate slot can save only one review. Calling again with the same target/base returns the original `record`, `already_saved=true` and `fresh_observations=false`, ignoring a new reason; when the entry finds the original record, it does not reread the platform. If two first requests run concurrently, the later saver may already have read the platform, but ultimately returns the original record saved first. `fresh_observations=false` describes only the returned material and cannot prove no read occurred in this invocation. A different number or base conflicts explicitly and cannot overwrite the record. `review-link-show` needs only the saved control-plane record and works offline without a token, original task files, Git or a still-visible platform. This record is included in consolidated schema 2 backups; load and backup check the same identity contract. External execution directories still need separate backups.

The HTTP save endpoint is `POST /api/projects/PROJECT/candidate-review-links`, with body `revision/task_id/run_id/candidate_sha/base_branch/review_number/reason`, protected by same-origin checks and `X-Ergora-Request: 1`. Offline reading uses `GET /api/projects/PROJECT/candidate-review-links/SAVED_SHA256`. A normal first link makes five bounded GETs to the provider without holding an SQLite write lock. Each has a 1 MiB complete-response limit, 20-second socket I/O timeout and no redirects/retries. The complete canonical link also has a separate 1 MiB limit; oversized content is rejected without truncation. Total wall time is not guaranteed to be 20 seconds. The reads form neither a shared snapshot nor CAS and cannot detect ABA; provider GETs may compute internal derived objects. Saving locally requests no platform business mutation and does not push or create/edit/merge PRs/MRs. The source page can read and save complete issues; candidate action pages continue under the [integration guide](issues.md#project-issue-sources).
