# Read-only tracker bindings and GitHub inspection

English · [简体中文](../zh-CN/projects/issues.md) · [Documentation](../README.md)

## Configure a read-only tracker binding

A project can bind a GitHub or GitLab tracker for read-only diagnostics (`ergora doctor --project PROJECT`) and explicit same-repository PR/MR review collection (`ergora review collect`). First register the business Git repository with `ergora project add`, then save a tracker binding with the project namespace and API address. The file below stores only an environment variable name; set the token value in the environment where the CLI runs.

```json
{
  "tool": "gitlab",
  "project": "team/subgroup/repository",
  "api_url": "https://gitlab.com/api/v4",
  "token_env": "GITLAB_TOKEN"
}
```

Save it as `tracker.json`, then bind it against the current project revision:

```bash
ergora project show PROJECT --raw
ergora project bind PROJECT tracker --binding tracker.json --revision 1
ergora doctor --project PROJECT --json
```

For `--revision`, use the current value returned by `ergora project show PROJECT --raw`. A GitHub binding uses `"tool": "github"` and `"project": "owner/repository"`, with API default `https://api.github.com` and REST version pinned to `2022-11-28` (override with `api_version` when needed). GitLab defaults to `https://gitlab.com/api/v4` and supports complete subgroup paths. Self-hosted APIs must use HTTPS; HTTP is allowed only on loopback. Public repositories can be read anonymously by omitting `token_env`; if a variable name is configured but unset, requests fail visibly. Unknown fields and credentials embedded in URLs are rejected, and redirects are never followed.

## Inspect GitHub read-only via `ergora ops github`

`ergora ops github` exposes strictly read-only, bounded GitHub inspection with zero write or mutation paths:

```bash
ergora ops github diagnostics --repo owner/repository
ergora ops github repo --repo owner/repository
ergora ops github issue --repo owner/repository 7
ergora ops github pr --repo owner/repository 11
ergora ops github refs --repo owner/repository feature/branch --base main
```

- By default, `ergora ops github` allows only `https://api.github.com` (pass `--allow-custom-api-url` with an HTTPS GitHub Enterprise URL or loopback fixture URL).
- When `GITHUB_TOKEN` (or `--token-env`) is unset, anonymous public reads are used; credentials are never sent over plaintext `http://`.
- Each GET request uses a 20-second socket I/O timeout, a 1 MiB complete-response limit, no redirects, and no automatic retries.
- Issue and PR bodies remain plain text marked `context_only: true` and never grant execution authority or trigger remote writes.

## Collect PR/MR review material

Use `ergora review collect` with a GitHub or GitLab binding JSON file to freeze a native PR/MR observation alongside exact local Git objects for offline review. See [Review Materials](../review/materials.md) for the complete collection and offline inspection workflow.

## Project tracker backend boundary

`ergora.issues.backends` (`IssueBackend`, `GitHubBackend`, `GitLabBackend`), `ergora.issues.identity`, and `ergora.issues.remote_readonly` own native paths, headers, response validation, and read-only field projections. They perform GET reads only: Ergora does not poll remote issue lists, post comments, mutate labels, or approve/merge PRs or MRs.

Continue: [Review Materials](../review/materials.md) · [Workflow Composition](../definitions/workflows/compose.md).
