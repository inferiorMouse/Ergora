# Use the local console

English · [简体中文](../zh-CN/operations/console.md) · [Documentation](../README.md)

## Sign in to the local console

`ergora ui web` displays the path to the login token file in the selected control home. Read the token on the serving machine and open `http://127.0.0.1:8977/?token=TOKEN`, substituting its value for `TOKEN`. The browser receives a session cookie and returns to the plain console URL. For API clients send the value as an `Authorization: Bearer TOKEN` header.

## Remote access

The service listens on loopback. From another machine, use SSH forwarding and sign in at the forwarded address.

```bash
ssh -L 8977:127.0.0.1:8977 user@server
```

Keep the token private. Send `X-Ergora-Request: 1` on same-origin requests that change state. See [diagnostics](../reference/cli.md#diagnose-and-repair) and [project sessions](../reference/cli.md#project-native-sessions).

## Use the pages

1. **Project overview** shows actual memory, Skills, source proposals and tool calls. Invoke a selected role once, optionally including active Skills, project-memory retrieval and template artifact requirements. Records preview stdout/diagnostics up to 64 KiB per stream; complete files remain in persistent run archives.
2. **Tool bindings** displays effective role/support bindings, lets you update project bindings against the current revision, and runs active `doctor` probes.
3. **Long-term memory** saves bodies, source URI/revision and optional expiry. A UTF-8 body file preserves a candidate's original text. Corrections prefill original expiry; explicitly clearing it removes expiry. Unedited bodies retain original newlines. The default view shows valid snapshots only. “Read all states” displays expired/deleted records and the server's observation time. An empty query rereads the valid list. History restoration selects one original revision and appends a restored revision with original expiry; deletion is irreversible. Save/restore/delete show complete receipts only in the submitting form; explicitly refresh afterward to read state. On an abnormal reply, check the original record first. See [candidate saving](../improvement/retrospectives.md#generate-a-provenance-bound-memory-retrospective-candidate) and [expiry](../improvement/memory.md#memory-expiry-and-retrieval).
4. **Source observation** takes URLs and total byte/time budgets. Changed content creates proposals for review; bodies display as text. Reviewing does not automatically write memory or alter Skills. Refresh the list during execution, request cancellation and confirm the actual terminal state. An unresolved transfer after abnormal exit may conservatively exhaust the budget, requiring an explicitly created new observation task.
5. **Autopilot** starts, inspects, advances, pauses, decides, and stops checkpointed workflow runs under the run's live fencing epoch and decision ID (`expected_decision_id`), with fail-closed projection guards when state changes or STOP is active.
6. **Skill evolution** imports complete standard directories. The first version establishes an initial baseline; subsequent imports are candidates. Compare file/text differences, register a trusted suite, run both evaluations and compare. After passing the gate, give an adoption reason. A formerly active version can be restored with a rollback reason.
7. **Retrospective improvement** prepares, inspects, and exports provenance-bound Skill, memory, and workflow candidates from completed runs without automatically adopting them.
8. **Agent and composition library** browses, imports, revises, previews, compares, and freezes versioned Agent and Workflow definitions into immutable complete manifests.

In “Import directory”, use a path on the console host. Refresh to read back the registered versions. Select the baseline, candidate and trusted suite. Run each evaluation explicitly and compare the two original run IDs. Changing the selection clears the comparison. Check the head revision before choosing “Adopt candidate” or “Roll back to this version”. Refresh to verify the result. See [evaluation and adoption](../improvement/skills-and-evaluation.md) for the evidence requirements.

After import, suite registration, adoption or rollback, the current form becomes a complete request/result receipt without automatic resubmission or window closing. On an abnormal evaluation/write reply, first refresh and check original evaluations, versions and history. An uncertain evaluation reply keeps this window's project evaluation locked; after checking, explicitly select “Original records checked; allow a new evaluation”. Reloading the browser discards temporary UI locks, while the original request may still execute: check original records first. Replies may be lost after an operation executed. After leaving the original page or closing/replacing the window, late replies do not open windows, notify or refresh a later page. Original operations may still finish; return to the original project to read their records. Receipts are not stored across page reloads; use persistent original records and the CLI to reconcile.

### Console shortcuts and safety boundaries

The web console binds five local shortcuts (`Ctrl+K`/`Cmd+K` command palette, `Esc` close overlay, `Alt+R` refresh workspace, `Alt+T` toggle Obsidian Dark/Light theme, `Alt+G` open Goal Mode drawer). All dynamic text renders strictly through DOM `Text` nodes, and all state-changing `/api/*` requests require loopback same-origin headers (`X-Ergora-Request: 1`) and explicit operator submission. Editing definitions, saving drafts, or previewing compositions never automatically starts an Autopilot run.

See [integrations](../improvement/workflow.md) for complete evaluator JSON protocols and source snapshots.
