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

1. **Project overview** shows actual memory, Skills, source proposals and tool calls. Invoke a selected role once, optionally including active Skills, project-memory retrieval and template artifact requirements. Records preview stdout/diagnostics up to 64 KiB per stream; complete files remain in persistent run archives. The fixed six-stage diagram describes the protocol, without inventing task state.
2. **Long-term memory** saves bodies, source URI/revision and optional expiry. A UTF-8 body file preserves a candidate's original text. Corrections prefill original expiry; explicitly clearing it removes expiry. Unedited bodies retain original newlines. The default view shows valid snapshots only. “Read all states” displays expired/deleted records and the server's observation time. An empty query rereads the valid list. History restoration selects one original revision and appends a restored revision with original expiry; deletion is irreversible. Save/restore/delete/projection synchronization show complete receipts only in the submitting form; explicitly refresh afterward to read state. On an abnormal reply, check the original record first. See [candidate saving](../improvement/retrospectives.md#generate-a-provenance-bound-memory-retrospective-candidate) and [expiry](../improvement/memory.md#memory-expiry-and-retrieval).
3. **Skill evolution** imports complete standard directories. The first version establishes an initial baseline; subsequent imports are candidates. Compare file/text differences, register a trusted suite, run both evaluations and compare. After passing the gate, give an adoption reason. A formerly active version can be restored with a rollback reason.
4. **Source observation** takes URLs and total byte/time budgets. Changed content creates proposals for review; bodies display as text. Reviewing does not automatically write memory or alter Skills. Refresh the list during execution, request cancellation and confirm the actual terminal state. An unresolved transfer after abnormal exit may conservatively exhaust the budget, requiring an explicitly created new observation task.
5. **Workflow design** displays the work-unit DAG and validates dependency, path and scope edits before saving a draft. The tools page lists original Forge candidate records. Use the CLI for native candidate operations.

The Skill page accepts [complete directories exported from retrospective candidates](../improvement/retrospectives.md#generate-a-provenance-bound-skill-retrospective-candidate). In “Import directory”, enter its path on the console machine and check the complete response. Close the window and use “Refresh” at the upper right to read registered versions. Select baseline, candidate and a maintainer-registered trusted suite, and explicitly run each evaluation. Both buttons share a project/control-directory-specific in-flight lock in this window. Switching tabs or refreshing within the page does not release it. Complete original records display the submitted digest/suite and each case result. After refreshing, select those exact two run IDs, then “Compare evaluation evidence”. Changes to version, suite or run remove old comparison/adoption forms and require another comparison. Current version/suite selection supplies the next evaluation only. Adoption consumes the two selected original evaluation records and displayed head revision; review actual identities in the complete comparison.

eligible only means the original evaluation gate passed. After reviewing complete evidence/head revision and entering a reason, explicitly “Adopt candidate”. The server rechecks suite, provenance and concurrent head. After the original result, explicitly refresh and check active revision/version lists. To roll back, choose “Roll back to this version” beside a formerly active version, check digest/revision and submit a reason, then refresh and read back. Import, completed evaluation, a passed gate, adoption and rollback keep their separate semantics.

After import, suite registration, adoption or rollback, the current form becomes a complete request/result receipt without automatic resubmission or window closing. On an abnormal evaluation/write reply, first refresh and check original evaluations, versions and history. An uncertain evaluation reply keeps this window's project evaluation locked; after checking, explicitly select “Original records checked; allow a new evaluation”. Reloading the browser discards temporary UI locks, while the original request may still execute: check original records first. Replies may be lost after an operation executed. After leaving the original page or closing/replacing the window, late replies do not open windows, notify or refresh a later page. Original operations may still finish; return to the original project to read their records. Receipts are not stored across page reloads; use persistent original records and the CLI to reconcile.

### Edit work-unit drafts

After loading a governance or large-development template, edit unit ID, dependencies, writable paths and task description in the form, then “Update unit draft”. Alternatively edit complete JSON and “Validate and load JSON”. Unapplied form and JSON text remain separate; neither directly overwrites unapplied text in the other. While unapplied text exists, save/download/add/delete/undo are disabled. Switch units to continue editing or explicitly discard the corresponding text. The original contract compiler validates JSON and final saves; graphical operations cannot grant extra permissions.

Renaming updates dependency references. Add/delete/form-apply/JSON-apply support undo/redo. History retains up to 50 snapshots totaling 4 MiB on this page, evicting oldest snapshots when over budget. If one input alone exceeds the budget, only that current input remains. Reopening preserves the current buffer and rebuilds history. Drag positions, zoom and viewport are saved separately from task JSON; “Rearrange” changes display only.

After changing draft ID, save as a new draft. To modify an existing draft, open it from “Saved drafts” first. The page uses only the loaded target revision or one returned by this session's save receipt, without automatically adopting revisions from a refreshed list. On conflict, retain edits, copy/download anything to preserve, then explicitly reload. Typing during saving retains newer text; a late reply records only the original submitted snapshot's save fact.

Browser buffers are separate by control directory and project. Editing can continue across page/project switches and refreshes. Retention after closing a browser depends on session-restore settings; explicitly “Save draft” for long-term storage. A browser-storage quota warning means retain the page and copy unfinished text, including invalid JSON. For a damaged buffer, use “Download raw buffer” and “Explicitly clear browser buffer”; preserve the original before clearing. Loading a template or saved draft asks before replacing unsaved changes. Editing, saving and downloading do not start Development Tasks automatically.

See [integrations](../improvement/workflow.md) for complete evaluator JSON protocols, source snapshots and ReMe configuration.
