# Read and freeze project issue context

English · [简体中文](../zh-CN/projects/issues.md) · [Documentation](../README.md)

## Read project issue context

An ordinary project can read an explicit issue without installing the reference executor, starting services or configuring a model. First register the business Git repository with `ergora project add`, then save a tracker binding; configure the project namespace and API address separately. The file below contains only a variable name. Set the environment variable's value in the same environment that starts the CLI/Web service.

```json
{
  "tool": "gitlab",
  "project": "team/subgroup/repository",
  "api_url": "https://gitlab.com/api/v4",
  "token_env": "GITLAB_TOKEN"
}
```

Save it as `tracker.json`, then run:

```bash
ergora project show PROJECT --raw
ergora project bind PROJECT tracker --binding tracker.json --revision 1
ergora project issue show PROJECT 7
```

For `--revision`, use the current value returned by `ergora project show PROJECT --raw`. A GitHub binding uses `"tool":"github"` and `"project":"owner/repository"`, with API default `https://api.github.com`. The REST version is pinned to `2022-11-28` by default; use `api_version` to explicitly choose a supported date version. GitLab defaults to `https://gitlab.com/api/v4` and supports complete subgroup paths. Self-hosted APIs must use HTTPS; HTTP is supported only for loopback. Public issues can be read anonymously by omitting `token_env`; if a variable name is configured but its environment value is absent, the operation fails visibly. Unknown fields and credentials in URLs are rejected; the interface does not follow redirects.

The `ergora project issue show` argument is a GitHub repository issue number or a GitLab project issue iid; the response records the global native ID separately. It returns the complete title/body/labels, native state and update time, ETag if present, raw response SHA256, API address/namespace, project revision/configuration digest and the time of this observation. The body remains text, marked `context_only:true`. `show` does not save it; use `capture` below for persistence. It does not scan remote lists, read comments, dispatch work or write back. ETags, update times and digests are observation clues; they provide neither write CAS nor task approval.

`GET /api/projects/PROJECT/issues/7` uses the same observation logic as the CLI. A registered project must use its registered tracker kind and namespace. Updating a binding creates a project revision and leaves historical task inputs unchanged. Check the actual API host separately when matching a source across installations.

Only ordinary GitHub issues/GitLab project issues are accepted. GitHub PRs, GitLab non-issue types and incompatible responses are rejected explicitly. Each operation makes one GET with a 20-second socket I/O timeout and a 1 MiB complete-response limit, with no automatic retry. This is not a 20-second wall-time guarantee for the entire call. Authentication, unavailability, redirect, size-limit and truncation failures are not disguised as empty issues. See the [integration guide](#project-issue-sources) for detailed interface tradeoffs and the unverified self-hosted scope.

## Save issues and link task context

`capture` explicitly reads and saves one complete, immutable issue context. Reading a saved snapshot later does not require a working current tracker or credentials; use the same control directory `--home` for all commands. Check the current project revision first, then run:

```bash
ergora project issue capture PROJECT 7 --revision 2
ergora project issue snapshots PROJECT --limit 20
ergora project issue snapshot PROJECT SNAPSHOT_SHA
```

capture returns `snapshot.sha256`, `snapshot.first_observed_at` and this call's `observed_at`. The SHA binds the complete observation and the tracker configuration used for it, including the API base address, namespace, issue number/iid, native ID, body, response digest and project revision; configuration stores only the credential variable name. The first-save time is excluded from the content SHA. Rereading identical content/configuration returns the original snapshot; an issue update produces a new snapshot. Changing configuration during the GET still saves an observation explicitly marked with the original revision. The raw HTTP response body is not saved; `response.sha256` is only its byte digest.

To link a snapshot to an already published task, read `intent_sha256` from the original creation receipt at `STATE/ergora/task-creations/TASK.result.json` in the registered execution state. Use it as `CREATION_SHA` with the original task ID, snapshot digest and a reason. Substitute the current project revision for `2`.

```bash
ergora project issue link-task PROJECT SNAPSHOT_SHA TASK --creation-sha256 CREATION_SHA --revision 2 --reason "Source referenced by this work"
ergora project issue links PROJECT --snapshot SNAPSHOT_SHA --limit 20
ergora project issue links PROJECT --task TASK --limit 20
```

A task and snapshot can each have multiple links. Repeating an existing link returns its original time and reason, even with a stale revision. A new link requires the current project revision and the exact published creation. If the creation record is absent or inconsistent, reconcile it with the installation that owns it. `created_revision` records the project revision at creation. The link records operator-supplied context only (`context_only: true`, `execution_authorized: false`). It leaves task inputs and approvals unchanged and cannot dispatch work or establish source ownership.

Both lists return bounded metadata only; read complete bodies through individual snapshots. `--limit` is 1–100. If `next_cursor` is nonempty, pass it unchanged to `--after` and keep the same project/filters. Content added during pagination that sorts before the cursor requires rereading from the first page. This query discovers saved records; it is neither a fixed view nor dispatch deduplication. If a capture response is lost, query the local list; another capture may observe updated content.

HTTP and CLI share the same use cases. POST retains local Origin and `X-Ergora-Request: 1` protection:

|Operation|HTTP endpoint/body|
|---|---|
|Save|`POST /api/projects/PROJECT/issues/7/snapshots`, `{"revision":2}`|
|Snapshot metadata list|`GET /api/projects/PROJECT/issue-snapshots?limit=20&after=CURSOR`|
|Complete snapshot|`GET /api/projects/PROJECT/issue-snapshots/SNAPSHOT_SHA`|
|Link|`POST /api/projects/PROJECT/issue-links`, `{"snapshot_sha256":"…","task_id":"TASK","creation_sha256":"…","revision":2,"reason":"…"}`|
|Link list|`GET /api/projects/PROJECT/issue-links?task_id=TASK&snapshot_sha256=SNAPSHOT_SHA&limit=20`; both filters are optional, and `after` is supported|

The control database stores snapshots and links. Include it in the [offline backup](../operations/backup-recovery.md). Back up external execution directories separately. A context link cannot reconstruct a task. [State migration](../architecture/state-migrations.md) · [Candidate comments](candidate-actions.md#post-an-issue-comment-for-an-exported-candidate)

## Read and save issues on the page

After selecting the current project's GitHub or GitLab source under “Tool bindings,” open “Issue sources,” enter an issue number/iid and click “Read current issue.” Reading the platform requires an explicit click; entering the page reads only the local snapshot list. The title, complete body, native ID, API source, project revision and response digest appear as text, and you can expand the complete record.

“Reread and save snapshot” reads the platform again and saves using the project revision currently held by the page. Platform content may have changed, so check the returned complete snapshot. Saving does not create or start a task, or send comments, labels or PRs/MRs. If the project revision changes, click “Refresh” at the top before operating. If saving is unconfirmed, use “Reread list” first to check; a failed response does not establish that nothing was saved.

The snapshot reader displays the saved original by SHA-256; a new observation can have a different digest.

## Use a saved snapshot

Read the immutable snapshot by its SHA-256 and select its exact bytes as context when preparing a workflow. Preserve the source repository, issue number and observation time. [Prepare a leaf](../definitions/workflows/leaf-calls.md)

## Project issue sources

Use `manual` for local tracking or bind `github` or `gitlab` for explicit issue reads. The API host and namespace identify the observation. CLI and HTTP use the same bindings and retain only a credential variable name. Reading a snapshot needs no external executor. Candidate actions require the original creation and export records.

New implementations in this family follow the existing `IssueBackend` Interface. The family owns native paths, headers, identities, and field projections, registers in its family mapping, and adds a component description; upper use cases do not dispatch by vendor. Native issue reads, repository / exact ref and specified review reads, and comment operations each have actual contracts. Unimplemented operations explicitly reject requests; registering a component description does not make them available. Labels are an optional native capability; strict append on GitLab currently remains unsupported.

Use [candidate actions](candidate-actions.md) for comments, GitHub labels, exact ref checks and local links to an existing PR or MR. Each operation has its own receipt. A local association cannot confirm a remote write or authorize another attempt. The interface does not poll issue lists or create or merge PRs or MRs.

Continue: [workflow composition](../definitions/workflows/compose.md) · [Observe and write back an exact candidate](candidate-actions.md).
