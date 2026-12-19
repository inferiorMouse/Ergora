# Auto-generated code map

English · [简体中文](../zh-CN/architecture/CODE_MAP.md) · [Module Map](module-map.md)

> **Do not edit manually.** Generated deterministically from `src/ergora/**/*.py` by `scripts/dev/gen_code_map.py` and verified by `tests/test_repo_governance.py`.
> Check this map before proposing new helpers, resolvers, CLI commands, or subsystems to avoid re-implementing existing capabilities.

- **Tracked Python modules**: `323` files (`125,353` lines)
- **Packages**: `(root)`, `agents`, `agents/attempts`, `agents/backend_adapters`, `agents/checks`, `agents/mcp`, `agents/repository`, `agents/sessions`, `agents/tools`, `agents/workflows`, `autopilot`, `autopilot/attempts`, `autopilot/coordination`, `autopilot/dispatch`, `autopilot/exports`, `autopilot/inputs`, `autopilot/policy`, `autopilot/prompts`, `autopilot/settlement`, `autopilot/state`, `autopilot/workspace/execution`, `autopilot/workspace/git`, `autopilot/workspace/receipts`, `configuration`, `data/drivers`, `definitions`, `evidence`, `execution`, `graph`, `improvement`, `interfaces`, `interfaces/http`, `interfaces/presentation`, `interfaces/terminal`, `interfaces/tui`, `issues`, `operations`, `review`, `runtime`, `runtime/gpu`, `runtime/jobs`, `runtime/process`, `storage`

## `(root)` (5 files, 90 lines)

- **`src/ergora/__init__.py`** (3 lines) — Project-scoped collaboration and continuous improvement.
- **`src/ergora/__main__.py`** (4 lines)
- **`src/ergora/_paths.py`** (7 lines) — Physical roots shared by resource reads, process entrypoints and source identity.
- **`src/ergora/identity.py`** (34 lines) — Canonical JSON bytes used to bind stored and native receipts.
  - Public: `canonical_json_bytes()` (L10), `canonical_sha256()` (L15), `sha256_bytes()` (L20), `sha256()` (L25), `nonblank_text()` (L29), `git_oid()` (L33)
- **`src/ergora/stdio.py`** (42 lines) — Complete UTF-8 writes for command output and subprocess frames.
  - Public: `write_all()` (L8), `write_utf8()` (L22), `emit_utf8()` (L30), `emit_json()` (L39)

## `agents` (4 files, 1,613 lines)

- **`src/ergora/agents/candidate_checks.py`** (258 lines) — Prepare and read an explicitly authorized independent fixed check operation.
  - Public: `main()` (L252)
- **`src/ergora/agents/review_requests.py`** (505 lines) — Bind complete review sources to original, independently callable leaf inputs.
  - Public: `task_identity()` (L53), `prepare_graph_task()` (L91), `prepare()` (L126), `verify()` (L139), `prepare_finding()` (L236), `report()` (L389), ... (+1 more)
- **`src/ergora/agents/run_inspection.py`** (361 lines) — Read original runs, process identities, telemetry and bounded output.
  - Public: `recent_run_count()` (L29), `runs()` (L36), `confirm_original_input()` (L42), `confirm_original_result()` (L57), `inspect_run()` (L215), `output()` (L306)
- **`src/ergora/agents/runs.py`** (489 lines) — Invoke an admitted Agent, account for time and settle its original result.
  - Public: `run_agent()` (L39), `run_input()` (L185), `run_workspace()` (L271)

## `agents/attempts` (5 files, 2,171 lines)

- **`src/ergora/agents/attempts/invocation.py`** (1217 lines) — Agent capabilities and native invocations, independent of workflow templates.
  - Public: `validate_stage_timing()` (L152), `write_stage_timing()` (L168), `build_pre_launch_stage_timing()` (L175), `binding_for()` (L933), `validate_binding()` (L939), `executable()` (L943), ... (+5 more)
- **`src/ergora/agents/attempts/report_sources.py`** (101 lines) — Rebuild report provenance from the original prompt and its authenticated read grants.
  - Public: `assess()` (L61), `project_observation()` (L76)
- **`src/ergora/agents/attempts/run_admission.py`** (291 lines) — Prepare role input and validate composition permissions, backend binding and workspace.
  - Public: `check_restricted_permissions()` (L87), `preflight_graph_leaf()` (L228), `check_input()` (L241)
- **`src/ergora/agents/attempts/run_delivery.py`** (405 lines) — Bind Task MCP delivery and nonrenewable wall reservations to the original input.
  - Public: `task_mcp_grant_digest()` (L31), `verified_input_scope()` (L51), `verified_failed_reads()` (L165), `observed_read_coverage()` (L179), `external_delivery()` (L206), `verified_optional_uris()` (L219), ... (+4 more)
- **`src/ergora/agents/attempts/run_records.py`** (157 lines) — Publish native attempt artifacts, durable session packets and interrupted outcomes.
  - Public: `attempt_artifact_paths()` (L34), `record_interrupted_attempt()` (L120)

## `agents/backend_adapters` (12 files, 4,916 lines)

- **`src/ergora/agents/backend_adapters/antigravity.py`** (1644 lines) — Antigravity CLI and restricted invocation policy.
  - Public: `cleanup_workspace_scratch_dir()` (L657), `class ReadonlyToolAudit` (L1008), `class AntigravityBackend` (L1067)
- **`src/ergora/agents/backend_adapters/base.py`** (372 lines) — Shared native Agent backend invocation contract.
  - Public: `class MalformedResultJSON` (L24), `parse_result_json()` (L28), `class ProgressEvent` (L35), `class TokenUsage` (L46), `class ProviderMetrics` (L62), `class AdapterTelemetry` (L103), ... (+8 more)
- **`src/ergora/agents/backend_adapters/claude.py`** (174 lines) — Claude Code commands and structured result decoding.
  - Public: `class ClaudeCodeBackend` (L43)
- **`src/ergora/agents/backend_adapters/codex.py`** (800 lines) — Codex invocation and original native session evidence.
  - Public: `class CodexBackend` (L312)
- **`src/ergora/agents/backend_adapters/command.py`** (29 lines) — Configured command and stage protocol execution.
  - Public: `class CommandBackend` (L9)
- **`src/ergora/agents/backend_adapters/deepseek.py`** (486 lines) — DeepSeek Harness and headless CLI commands and results.
  - Public: `class DeepSeekHarnessBackend` (L193), `class DeepSeekCliBackend` (L371)
- **`src/ergora/agents/backend_adapters/grant_walk.py`** (252 lines) — Bounded grant-first inode comparison for Antigravity's effective Landlock grants.
  - Public: `class Mount` (L22), `class Limits` (L30), `class Scan` (L84)
- **`src/ergora/agents/backend_adapters/headless.py`** (71 lines) — Shared process and event helpers for native headless CLIs.
  - Public: `read_events()` (L14), `transcript_events()` (L21), `headless_turn()` (L35), `check_headless_cwd()` (L55), `class HeadlessCliBackend` (L60)
- **`src/ergora/agents/backend_adapters/miniswe.py`** (57 lines) — Native mini-swe-agent driver commands.
  - Public: `class MiniSweBackend` (L14)
- **`src/ergora/agents/backend_adapters/pi.py`** (452 lines) — Native pi JSONL invocations with scoped, direct Task MCP tools.
  - Public: `class PiBackend` (L248)
- **`src/ergora/agents/backend_adapters/quota.py`** (478 lines) — Narrow explicit provider quota / usage-limit / rate-limit failure classifier.
  - Public: `sanitize_excerpt()` (L167), `read_bounded_tail()` (L198), `read_bounded_file()` (L218), `iter_json_lines()` (L234), `match_quota_text()` (L289), `has_diagnostic_payload()` (L317), ... (+2 more)
- **`src/ergora/agents/backend_adapters/registry.py`** (101 lines) — Resolve registered Agent tools to their native backend implementations.
  - Public: `supported_modes()` (L22), `enrich_model_catalog()` (L31), `supports_mode()` (L37), `scoped_mode()` (L42), `for_binding()` (L65), `effective_leaf_binding()` (L76), ... (+1 more)

## `agents/checks` (3 files, 754 lines)

- **`src/ergora/agents/checks/action_observations.py`** (64 lines) — Observe original actions through registered domain-owned native observers.
  - Public: `class FixedCheckJobIdentityError` (L10), `class FixedCheckStatus` (L15), `require_identity()` (L28), `register_observer()` (L36), `class ObservationControls` (L41), `observe()` (L47)
- **`src/ergora/agents/checks/active_fixed_check.py`** (437 lines) — Deliver one original fixed-check notice through a newly owned Codex App Server.
  - Public: `read_locator()` (L30), `command()` (L60), `run()` (L233), `receipt()` (L380)
- **`src/ergora/agents/checks/check_operations.py`** (253 lines) — Bounded candidate-check admission, observation and cancellation.
  - Public: `task_fixed_candidate_check()` (L37), `task_fixed_check_proof()` (L49), `register_action_observers()` (L159), `authorize_candidate_check()` (L187), `candidate_check_status()` (L205), `stop_candidate_check()` (L214), ... (+3 more)

## `agents/mcp` (10 files, 3,560 lines)

- **`src/ergora/agents/mcp/artifact_query.py`** (81 lines) — Launch bounded artifact queries for Task MCP under an owned worker deadline.
  - Public: `class QueryOptions` (L18), `query_artifact()` (L42)
- **`src/ergora/agents/mcp/audit.py`** (553 lines) — Authenticate native Task MCP receipts, recording delivered ranges and explicit ingestion contracts.
  - Public: `read_audit()` (L19), `verify_native()` (L35), `same_receipt()` (L46), `verify_preflight()` (L54), `native_receipt()` (L69), `validated_read_range()` (L104), ... (+6 more)
- **`src/ergora/agents/mcp/paging.py`** (357 lines) — Fit byte and line reads to the serialized response budget without splitting UTF-8.
  - Public: `class ReadOptions` (L17), `evidence_labels()` (L23), `merge_byte_spans()` (L33), `uncovered_spans()` (L57), `bounded_unread()` (L73)
- **`src/ergora/agents/mcp/resources.py`** (536 lines) — Resolve snapshot and artifact grants and index bounded source declarations.
  - Public: `is_inlined_in_prompt()` (L29), `is_optional_reference()` (L35), `is_required_attachment()` (L54), `exhaustive_uris()` (L59), `packet_resource()` (L115), `repo_resource()` (L152), ... (+9 more)
- **`src/ergora/agents/mcp/scope.py`** (267 lines) — Admit Skill attachments and publish immutable per-attempt tool and resource grants.
  - Public: `check_available()` (L24), `uninlined_skill_attachments()` (L44), `text_only_skill_attachment_remediation()` (L74), `text_only_skill_attachment_diagnostic()` (L115), `scope_resources()` (L142), `scope_tools()` (L178), ... (+3 more)
- **`src/ergora/agents/mcp/search.py`** (393 lines) — Search selected repository resources under byte, cold-read and preview limits.
  - Public: `class GrepOptions` (L17), `class RepositorySearch` (L248)
- **`src/ergora/agents/mcp/search_host.py`** (100 lines) — Keep provider credentials on the host and authenticate each leaf with a fresh token.
  - Public: `request()` (L28), `host()` (L63)
- **`src/ergora/agents/mcp/server.py`** (536 lines) — Serve and probe Task MCP over stdio with a bounded per-call audit.
  - Public: `launch()` (L30), `serve()` (L402), `probe()` (L481)
- **`src/ergora/agents/mcp/view.py`** (618 lines) — Mount a verified resource view and resolve scoped tool requests.
  - Public: `class ResourceView` (L36)
- **`src/ergora/agents/mcp/web_search.py`** (119 lines) — Public snippet search. Only the host worker sees provider credentials.
  - Public: `search()` (L76)

## `agents/repository` (5 files, 2,123 lines)

- **`src/ergora/agents/repository/git_blobs.py`** (314 lines) — Bound blob retention, cold reads and incremental byte-to-line indexes.
  - Public: `line_break_count()` (L48)
- **`src/ergora/agents/repository/git_object_store.py`** (544 lines) — Walk selected Git trees and verify pinned objects in the isolated repository.
- **`src/ergora/agents/repository/git_proxy.py`** (578 lines) — Authenticate bounded inventory and blob requests over the pinned local socket.
  - Public: `class GitObjectProxyServer` (L143)
- **`src/ergora/agents/repository/git_worker.py`** (299 lines) — Own a persistent cat-file process and its deadline-bound binary channel.
- **`src/ergora/agents/repository/repo_views.py`** (388 lines) — Verify and publish sealed repository inventories and Git object descriptors.
  - Public: `verify_repo_materialization()` (L121), `verified_git_index()` (L168), `repo_view_inventory_paths()` (L228), `class RepoViewOptions` (L238), `materialize_repo_view()` (L355)

## `agents/sessions` (7 files, 2,149 lines)

- **`src/ergora/agents/sessions/continuations.py`** (321 lines) — Verify continuation ancestry, recipient reservations and campaign releases.
  - Public: `continuation_run_id()` (L18), `released_campaign_slot()` (L42), `continuation_receipt()` (L149), `campaign_recipient_receipt()` (L226), `campaign_preclaim_revoked()` (L297)
- **`src/ergora/agents/sessions/job_readback.py`** (276 lines) — Own one independently guarded native read for a frozen Campaign task.
  - Public: `class CampaignReadback` (L36)
- **`src/ergora/agents/sessions/recipient.py`** (256 lines) — Deliver original result and assignment wake intents to their authorized local recipients.
  - Public: `class CodexRecipient` (L37)
- **`src/ergora/agents/sessions/recipient_gate.py`** (457 lines) — Bind a local native continuation to its original Campaign readback and STOP fence.
  - Public: `class RecipientBlocked` (L53), `require_supported_recipient()` (L57), `verified_source()` (L62), `check_wake_commands()` (L93), `verified_receipt_recovery()` (L101), `assignment_wait()` (L120), ... (+7 more)
- **`src/ergora/agents/sessions/session_dispatch.py`** (382 lines) — Reserve, launch and stop interactive turns under their original session lock.
  - Public: `continue_session()` (L124), `stop_session()` (L350)
- **`src/ergora/agents/sessions/session_records.py`** (255 lines) — Observe native session turns, authority and correction evidence.
  - Public: `class ObservationLimitError` (L24), `class SessionRejected` (L28), `sessions()` (L224), `inspect_session()` (L240)
- **`src/ergora/agents/sessions/session_worker.py`** (202 lines) — Execute a reserved native turn and settle the original session packet.
  - Public: `session_main()` (L24)

## `agents/tools` (4 files, 991 lines)

- **`src/ergora/agents/tools/_job_controls.py`** (55 lines) — Verify local worker execution controls against the admitted isolation grant.
  - Public: `local()` (L10), `failure()` (L36), `reopen()` (L49)
- **`src/ergora/agents/tools/job_gpu.py`** (123 lines) — Admit a frozen local GPU lease and verify release against the original guard.
  - Public: `selected_pool()` (L16), `lease()` (L34), `class UnverifiedGpuRelease` (L66), `verify_release()` (L70)
- **`src/ergora/agents/tools/job_tool.py`** (693 lines) — Operator-selected JobRunner operations for frozen workflow tool nodes.
  - Public: `is_blackbox()` (L44), `blackbox_identity()` (L48), `attempt_bytes()` (L55), `prepare()` (L87), `artifact_grant_paths()` (L181), `verify_blackbox_output()` (L198), ... (+7 more)
- **`src/ergora/agents/tools/workflow_tools.py`** (120 lines) — Installed tool operations shared by standalone graph execution and its catalog.
  - Public: `operation_identity()` (L17), `resolve()` (L46), `is_read_only_analyzer()` (L53), `catalog_nodes()` (L59), `admit_tools()` (L92)

## `agents/workflows` (12 files, 3,257 lines)

- **`src/ergora/agents/workflows/flow_map.py`** (78 lines) — Resolve and verify the original FlowMap producer for a workflow input.
  - Public: `class FlowMapBlocked` (L20), `flow_map_producers()` (L28), `validate_flow_map_payload()` (L57)
- **`src/ergora/agents/workflows/graph_bindings.py`** (383 lines) — Resolve standalone and Autopilot bindings and preflight the selected leaves.
  - Public: `class RoundOptions` (L63), `select_graph_leaf_binding()` (L115), `class BoundRoundOptions` (L336), `bind_round_options()` (L347)
- **`src/ergora/agents/workflows/graph_execution.py`** (511 lines) — Reserve and settle standalone nodes with the shared round coordinator.
- **`src/ergora/agents/workflows/graph_followup.py`** (186 lines) — Corroborate fixed follow-up and packaging consultation results from original runs.
- **`src/ergora/agents/workflows/graph_inputs.py`** (409 lines) — Compile and reconstruct frozen leaf inputs, route records and reservation identities.
  - Public: `class PinnedFixedReview` (L35), `bounded_json()` (L85), `leaf_result_schema()` (L122), `class GraphLeafInputs` (L174)
- **`src/ergora/agents/workflows/graph_inspection.py`** (459 lines) — Project verified leaf, route and tool observations from a saved graph.
  - Public: `inspect_graph()` (L267)
- **`src/ergora/agents/workflows/graph_recovery.py`** (195 lines) — Reconstruct the saved frontier and verify recovery clocks, owners and fixed reads.
- **`src/ergora/agents/workflows/graph_routes.py`** (176 lines) — Commit route checkpoints, operator selections and their bound child invocations.
  - Public: `route_decision()` (L21), `choose_agent()` (L31), `check_route_checkpoint()` (L43), `publish_route_record()` (L55), `accept_route_action()` (L76), `selects_follow_up()` (L100), ... (+3 more)
- **`src/ergora/agents/workflows/graph_verification.py`** (227 lines) — Reserve and reconcile fixed-check reads against their original deadline and proof.
  - Public: `check_fixed_read_cutoff()` (L79), `prepare_verification()` (L87), `read_verification()` (L105), `finish_verification()` (L126), `restore_fixed_read()` (L154), `recheck_fixed_read()` (L205)
- **`src/ergora/agents/workflows/graphs.py`** (382 lines) — Freeze, launch and resume standalone workflow graphs.
  - Public: `run_graph()` (L67), `resume_graph()` (L176), `recover_leaf()` (L250), `recover()` (L289)
- **`src/ergora/agents/workflows/packaging_consultation.py`** (123 lines) — The original supervised packaging question and the reply it can consume.
  - Public: `binding()` (L16), `requester_task()` (L57), `class PackagingHandoff` (L68), `request()` (L79), `task()` (L93), `reply()` (L99), ... (+1 more)
- **`src/ergora/agents/workflows/replay.py`** (128 lines) — Execute a frozen workflow case against a metered model and original tool fixtures.
  - Public: `class ReplayBudget` (L20), `class ReplayRequest` (L28), `run_case()` (L33)

## `autopilot` (3 files, 1,281 lines)

- **`src/ergora/autopilot/__init__.py`** (1 lines)
- **`src/ergora/autopilot/handoff.py`** (513 lines) — Export and inspect accepted proposals and attach operator execution evidence.
  - Public: `class EvidenceSubmission` (L38), `export_execution_handoff()` (L83), `inspect_handoff()` (L257), `list_handoffs()` (L273), `attach_execution_evidence()` (L313), `verify_evidence_packet()` (L405), ... (+1 more)
- **`src/ergora/autopilot/supervisor.py`** (767 lines) — Conversational template Supervisor backed by persistent Autopilot state.
  - Public: `class OpenSessionOptions` (L68), `class TurnContext` (L79), `validate_session_id()` (L87), `load_session()` (L147), `list_sessions()` (L156), `open_session()` (L190), ... (+4 more)

## `autopilot/attempts` (7 files, 3,131 lines)

- **`src/ergora/autopilot/attempts/_agent_receipts.py`** (799 lines) — Read original Agent receipts and derive verdicts bound to the frozen leaf input.
  - Public: `class VerifiedLeafReceipt` (L64), `classify_verdict_token()` (L73), `extract_dict_fields()` (L84), `extract_structured_fields()` (L107), `matches_policy()` (L121), `retryable_response()` (L155), ... (+15 more)
- **`src/ergora/autopilot/attempts/_completion.py`** (694 lines) — Verify completed work, independent acceptance and final approval against admission.
  - Public: `verify_completed_workspace_leaf()` (L37), `load_admitted_acceptance_command()` (L150), `acceptance_report_matches()` (L173), `acceptance_check_row()` (L180), `verified_check_row()` (L201), `requires_workspace_verification()` (L212), ... (+21 more)
- **`src/ergora/autopilot/attempts/_outcomes.py`** (391 lines) — Verify native results and classify timeouts, transport failures and custom outcomes.
  - Public: `class LeafVerificationTarget` (L26), `apply_external_wait()` (L85), `outcome_from_custom_runner()` (L103), `transport_drop()` (L242), `native_transport_drop()` (L246), `inspect_verified_leaf_outcome()` (L355)
- **`src/ergora/autopilot/attempts/_receipts.py`** (349 lines) — Verify completed leaves against the original Agent run or tool operation.
  - Public: `verify_leaf()` (L19), `verify_replaced_review()` (L63), `verify_pending_response_retries()` (L136), `verify_journaled_attempts()` (L155), `has_review_retry()` (L219), `requires_review_journal()` (L228), ... (+1 more)
- **`src/ergora/autopilot/attempts/_routing.py`** (261 lines) — Select admitted backends, bound compilation and freeze prompt capacity.
  - Public: `verify_run_binding()` (L28), `class LeafAdmissionRejectionError` (L36), `class LeafTask` (L77), `routing_for_leaf()` (L171), `validate_codex_routing()` (L243)
- **`src/ergora/autopilot/attempts/gpu_job_owner.py`** (62 lines) — Give a detached local GPU Job its own long-lived guard owner on Linux.
- **`src/ergora/autopilot/attempts/tool_nodes.py`** (575 lines) — Frozen tool selections and exact-operation readback for checkpointed graphs.
  - Public: `class ToolEnded` (L38), `grant_clock()` (L53), `remaining_budget()` (L59), `submit_exploratory_probe()` (L72), `selection()` (L118), `request()` (L125), ... (+11 more)

## `autopilot/coordination` (7 files, 6,524 lines)

- **`src/ergora/autopilot/coordination/_council.py`** (222 lines) — Optional host composition of a read-only council before ordinary two-leaf Forge.
  - Public: `recommendation()` (L37), `require_ordinary_feedback()` (L159), `prepare()` (L165), `admit_writer()` (L206)
- **`src/ergora/autopilot/coordination/_dossier.py`** (197 lines) — Seal the original council proposals with their authorized common inputs and host receipts.
  - Public: `research_evidence()` (L22), `inspect()` (L125), `verify_import()` (L131), `read_opening()` (L142), `require_ordinary_inputs()` (L163), `import_evidence()` (L180)
- **`src/ergora/autopilot/coordination/_incident_projection.py`** (711 lines) — Read immutable round and attempt evidence without advancing an Autopilot run.
  - Public: `class IncidentProjection` (L38), `verify_cancelled()` (L134), `failure_observation()` (L147), `raw_events()` (L192), `interrupted_reads()` (L219), `project_indexed_skills()` (L257), ... (+11 more)
- **`src/ergora/autopilot/coordination/_review_planning.py`** (129 lines) — Bind review workflow and dispatch scope to the prior receipts and candidate packet.
  - Public: `verified_review_history()` (L40), `validate_candidate()` (L57), `class ReviewSelection` (L67), `select()` (L111)
- **`src/ergora/autopilot/coordination/_scheduler.py`** (2395 lines) — Durable Autopilot reservations, checkpoint gates, settlement and recovery.
  - Public: `extract_leaves()` (L58), `verify_dispatch_leaves()` (L125), `observe_in_flight_for_stop()` (L244), `finalize_stopping_if_idle()` (L271), `refresh_tool_attempts()` (L726), `refresh_workspace_attempts()` (L734), ... (+8 more)
- **`src/ergora/autopilot/coordination/engine.py`** (2026 lines) — Autopilot DAG execution engine facade with pluggable per-node human checkpoints.
  - Public: `bind_start_options()` (L134), `preview_start()` (L1126), `start_run()` (L1156), `class DistillSynthesisOptions` (L1354), `distill_terminal_lessons()` (L1377), `advance_run()` (L1448), ... (+17 more)
- **`src/ergora/autopilot/coordination/observer_input.py`** (844 lines) — Read complete original Autopilot telemetry without acquiring a run lock.
  - Public: `read()` (L150), `read_incident_projection()` (L160), `lesson_evidence()` (L800)

## `autopilot/dispatch` (3 files, 1,547 lines)

- **`src/ergora/autopilot/dispatch/_dispatch.py`** (239 lines) — Authorize dispatch and recover pending reservations before sending work.
  - Public: `prepare_tickets_locked()` (L192)
- **`src/ergora/autopilot/dispatch/_external_wait.py`** (665 lines) — Single-owner lifecycle orchestration for workspace executor external_wait handoffs.
  - Public: `cancelled_external_wait()` (L26), `suspend_live()` (L43), `suspend_on_recovery()` (L65), `suspend_entry_on_recovery()` (L97), `class PausedHeadMismatchError` (L109), `verify_paused_workspace_head()` (L113), ... (+11 more)
- **`src/ergora/autopilot/dispatch/_invocation.py`** (643 lines) — Launch agent and custom backends, monitor liveness and capture writer outcomes.
  - Public: `store_measurement_receipt()` (L432), `execute_dispatch_unlocked()` (L595)

## `autopilot/exports` (5 files, 1,323 lines)

- **`src/ergora/autopilot/exports/_handoff_acceptance.py`** (210 lines) — Authenticate run acceptance, evidence trust and frozen manifest identity.
  - Public: `handoff_approval()` (L123)
- **`src/ergora/autopilot/exports/_handoff_evidence.py`** (339 lines) — Validate operator evidence packets, file digests and next-round input eligibility.
- **`src/ergora/autopilot/exports/_handoff_files.py`** (228 lines) — Validate handoff identifiers, normalized paths and bounded record values.
- **`src/ergora/autopilot/exports/_handoff_payloads.py`** (236 lines) — Build non-authorizing training and development payloads from accepted receipts.
- **`src/ergora/autopilot/exports/_handoff_receipts.py`** (310 lines) — Verify original attempts, ordered dependencies and handoff review coverage.

## `autopilot/inputs` (10 files, 4,616 lines)

- **`src/ergora/autopilot/inputs/_admission.py`** (695 lines) — Evaluate evidence trust and bind leaf membership, permissions and review requirements.
  - Public: `build_advisory_blocker_item()` (L34), `evaluate_evidence_trust()` (L147), `evaluate_run_evidence_trust()` (L182), `admission_report()` (L210), `frozen_review_requirement()` (L276), `require_unique_leaf_paths()` (L285), ... (+16 more)
- **`src/ergora/autopilot/inputs/_continuations.py`** (316 lines) — Freeze original wait evidence and project only the next leaf's authorized catalog.
  - Public: `seal_wait()` (L24), `verify_wait_seal()` (L67), `disclosure_audience()` (L190), `prepare()` (L274), `read_grants()` (L288)
- **`src/ergora/autopilot/inputs/_grants.py`** (303 lines) — Register and authenticate bounded external inputs and upstream artifact grants.
  - Public: `spilled_context()` (L31), `spilled_evidence()` (L40), `external_context()` (L82), `freeze_sibling()` (L113), `sibling_pointers()` (L132), `sibling_grants()` (L151), ... (+3 more)
- **`src/ergora/autopilot/inputs/_patches.py`** (275 lines) — Decode Git paths, index packet patches and enforce workspace exclusions.
  - Public: `diff_index()` (L217), `check_workspace_capture_exclusions_for_receipt()` (L252)
- **`src/ergora/autopilot/inputs/_provenance.py`** (778 lines) — Quota fallback decision validation and declared-vs-effective reviewer provenance.
  - Public: `check_independent_families()` (L54), `writer_isolation()` (L88), `verify_writer_handoff()` (L102), `control_bindings()` (L119), `bind_context()` (L150), `read_admitted_leaf_bindings()` (L160), ... (+12 more)
- **`src/ergora/autopilot/inputs/_receipt_inputs.py`** (490 lines) — Authenticate original Agent inputs, dispatch budgets and delivery evidence.
  - Public: `class ReceiptVerificationError` (L29), `effective_leaf_mode()` (L38), `requires_mcp_receipt()` (L48), `extended_wall_grant()` (L114), `requires_leaf_envelope()` (L131), `mcp_identity()` (L144), ... (+10 more)
- **`src/ergora/autopilot/inputs/_review_rotation.py`** (206 lines) — Follow-up review model rotation, backend allowlist checks, and review ledger assembly.
  - Public: `require_allowed_backend()` (L28), `rotate_review_models()` (L108), `achieved_rotation()` (L137), `review_route()` (L144), `review_ledger()` (L151), `carried_verdicts()` (L174), ... (+2 more)
- **`src/ergora/autopilot/inputs/_snapshots.py`** (669 lines) — Admit operator evidence, packet material and task context within the run budget.
  - Public: `class AdmissionSections` (L36), `freeze_review_history()` (L375), `class FrozenInputs` (L467), `freeze_inputs()` (L607)
- **`src/ergora/autopilot/inputs/_sources.py`** (464 lines) — Freeze source excerpts and probe repository case sensitivity for projection rules.
  - Public: `read_repo_text()` (L139), `record_repo_view_ci_dirs()` (L391), `lesson_scope()` (L410), `admission_repo_scope()` (L416), `freeze_repo_view()` (L435)
- **`src/ergora/autopilot/inputs/_views.py`** (420 lines) — Select authorized repository, packet and workspace views for each leaf.
  - Public: `verify_workspace_repo_ref()` (L101), `class WorkspaceViews` (L136), `is_candidate_reviewer()` (L205), `is_pre_writer_workspace_reader()` (L222), `is_round_planner()` (L231), `receives_trial_ledger()` (L235), ... (+4 more)

## `autopilot/policy` (9 files, 3,536 lines)

- **`src/ergora/autopilot/policy/_control_flow.py`** (108 lines) — Enforce admitted start floors and read control signals from original Agent receipts.
  - Public: `normalize_loop_rule()` (L12), `class InsufficientHeadroom` (L36), `check_headroom()` (L44), `route_schema()` (L52), `revision_target()` (L63), `node_revision_error()` (L67), ... (+3 more)
- **`src/ergora/autopilot/policy/_isolation_hints.py`** (61 lines) — Operator-only warnings about observed losses of requested isolation.
  - Public: `worker_warning()` (L30), `record()` (L42), `warn_degraded_isolation()` (L59)
- **`src/ergora/autopilot/policy/_types.py`** (311 lines) — Shared constants, dataclasses, and clock helpers for the Autopilot engine.
  - Public: `class MeasurementProvider` (L62), `class AutopilotConflictError` (L80), `class AutopilotNotFoundError` (L84), `class StartOptions` (L89), `class DecisionOptions` (L135), `class CheckpointOptions` (L158), ... (+7 more)
- **`src/ergora/autopilot/policy/benchmark.py`** (696 lines) — Frozen benchmark inputs, paired measurements and receipt-backed round decisions.
  - Public: `slots()` (L60), `run_slots()` (L64), `measurement_producers()` (L68), `upstream_paths()` (L78), `validate_grant()` (L86), `read_round()` (L163), ... (+13 more)
- **`src/ergora/autopilot/policy/experiment_cards.py`** (172 lines) — Validate and round-trip experiment cards as inert JSON or fenced Markdown.
  - Public: `format_experiment_cards()` (L108), `validate_ceiling()` (L113), `parse_loop_feedback()` (L130), `parse_experiment_cards()` (L162)
- **`src/ergora/autopilot/policy/paired.py`** (52 lines) — Shared numeric and identity checks for paired benchmark and workspace scoring.
  - Public: `comparator_score()` (L32), `measured_workspace_gain()` (L37)
- **`src/ergora/autopilot/policy/profiles.py`** (1392 lines) — Declarative Autopilot configuration parsing and reusable profile storage.
  - Public: `ensure_safe_dir()` (L181), `validate_profile_name()` (L198), `validate_checkpoint_target()` (L207), `looks_like_credential_key()` (L218), `declared_budget()` (L317), `timeout_ceiling()` (L328), ... (+33 more)
- **`src/ergora/autopilot/policy/slice_metrics.py`** (298 lines) — Committed workspace deltas and the slice policy frozen at development admission.
  - Public: `development_policy()` (L45), `class SliceEndpoints` (L159), `preflight_advisory()` (L189), `change_metrics()` (L234), `current_metrics()` (L260), `budget_exceeded()` (L265), ... (+2 more)
- **`src/ergora/autopilot/policy/trial_custody.py`** (446 lines) — Pure contracts for a sprint's expensive shots, reviews and candidate holds.
  - Public: `validate_measurement_contract()` (L43), `frozen_contract()` (L72), `validate_measure_request()` (L79), `reserved_contract()` (L91), `validate_measurement_receipt()` (L146), `canonical_receipt_digest()` (L176), ... (+14 more)

## `autopilot/prompts` (10 files, 3,525 lines)

- **`src/ergora/autopilot/prompts/_capacity.py`** (134 lines) — Estimate prompt headroom and admit packet delivery within compiled limits.
  - Public: `compute_leaf_prompt_budget()` (L17), `freeze_packet_diff_delivery_plan()` (L48), `compute_initial_prompt_budgets()` (L82), `prompt_headroom_diagnostics()` (L98), `check_initial_prompt_capacity()` (L117)
- **`src/ergora/autopilot/prompts/_feedback.py`** (318 lines) — Validate required flow maps and extract bounded blocker references from leaf results.
  - Public: `extract_flow_map_identities()` (L45), `class FlowMapBlockError` (L66), `extract_advisory_blockers_for_leaf()` (L272)
- **`src/ergora/autopilot/prompts/_patch_history.py`** (93 lines) — Factual writer advice from consecutive, already archived workspace rounds.
  - Public: `patch_history_notice()` (L65)
- **`src/ergora/autopilot/prompts/_premise.py`** (85 lines) — Compare delivered council facts separately from each critic's private lens and route.
  - Public: `freeze()` (L65), `verify()` (L80)
- **`src/ergora/autopilot/prompts/_project_skills.py`** (291 lines) — Choose automatic project Skills once, before sealing the run's complete manifest.
  - Public: `validate_targets()` (L21), `prepare_manifest()` (L270)
- **`src/ergora/autopilot/prompts/_staging.py`** (227 lines) — Compile and stage complete input sets within the remaining wall budget.
- **`src/ergora/autopilot/prompts/_task_context.py`** (679 lines) — Bind the shared task opening to projected context, host checks and workspace evidence.
  - Public: `verify_settled_workspace_captures_for_leaf()` (L191), `diagnostic_evidence_refs()` (L344), `freeze_actor_context()` (L457), `shared_task_prefix()` (L597)
- **`src/ergora/autopilot/prompts/_tasks.py`** (572 lines) — Compose leaf tasks and validate projected sections during reservation recovery.
  - Public: `freeze_host_workbench()` (L38), `build_leaf_task()` (L259), `class OpeningAttempt` (L345), `verify_opening_rendering()` (L360), `verify_leaf_task_prefix()` (L430)
- **`src/ergora/autopilot/prompts/_tickets.py`** (658 lines) — Verify timeout grants and reserve dispatch identities, routes and deadlines.
  - Public: `leaf_cap_is_binding()` (L35), `compute_leaf_timeouts()` (L41), `remaining_wall_seconds()` (L58), `class TicketBinding` (L277), `verify_auditor_checks()` (L282), `dispatch_pins()` (L291), ... (+1 more)
- **`src/ergora/autopilot/prompts/_upstream.py`** (468 lines) — Resolve producer receipts and fit direct, spilled and transitive evidence.
  - Public: `render_original_upstream()` (L60), `render_spilled_upstream()` (L104), `format_upstream_evidence()` (L419)

## `autopilot/settlement` (9 files, 3,408 lines)

- **`src/ergora/autopilot/settlement/_acceptance.py`** (525 lines) — Aggregate verified leaf receipts, review provenance and acceptance checks.
  - Public: `summarize_review_outcome()` (L122), `format_review_outcome()` (L164), `retryable_review_gaps()` (L261), `build_acceptance_report()` (L432), `incumbent_fields()` (L509), `verified_revision()` (L516)
- **`src/ergora/autopilot/settlement/_challenges.py`** (131 lines) — Preserve a challenged candidate across a single bounded operator decision.
  - Public: `hold()` (L75), `decide()` (L89)
- **`src/ergora/autopilot/settlement/_decisions.py`** (661 lines) — Bind operator requests to the active decision and apply approved transitions.
  - Public: `checkpoint_still_gates_pending()` (L22), `checkpoint_scope()` (L52), `release_pending_checkpoint_if_unblocked()` (L82), `apply_final_decision()` (L138), `apply_node_decision()` (L195), `apply_decision()` (L627)
- **`src/ergora/autopilot/settlement/_pauses.py`** (432 lines) — Derive operator choices and publish final and leaf checkpoint summaries.
  - Public: `quality_facts()` (L176), `final_choices()` (L191), `pause_at_leaf()` (L324), `pause_for_headroom()` (L412), `pause_challenge()` (L419)
- **`src/ergora/autopilot/settlement/_preverify.py`** (399 lines) — Detect changes between independent receipt verification and locked settlement.
  - Public: `class PreverifyStaleError` (L25), `prepare_counterfactual()` (L151), `round_state_key()` (L238), `preverify_round_workspace_evidence()` (L300), `entry_capture_key()` (L365), `verify_entry_capture()` (L383)
- **`src/ergora/autopilot/settlement/_progression.py`** (392 lines) — Archive rounds, schedule revisions and settle benchmark evidence.
  - Public: `begin_next_round()` (L72), `finalize_stopped()` (L132), `verify_benchmark_history()` (L189)
- **`src/ergora/autopilot/settlement/_resolution_signals.py`** (137 lines) — Derive a repair lesson from the completed observer's authenticated attempts.
  - Public: `response_eligible()` (L12), `extract_with_reason()` (L122)
- **`src/ergora/autopilot/settlement/_rollback.py`** (312 lines) — Resolve and restore operator-selected rollback targets from verified historical captures.
- **`src/ergora/autopilot/settlement/_settlement.py`** (419 lines) — Settle candidate trials, verify incumbents and advance the bounded loop.
  - Public: `warn_external_submission()` (L32), `record_reconciliation()` (L45), `sprint_boundary()` (L204), `finish_round_or_loop()` (L284), `diagnostic_pending()` (L357), `diagnostic_exit()` (L368), ... (+1 more)

## `autopilot/state` (12 files, 6,153 lines)

- **`src/ergora/autopilot/state/_checkpoints.py`** (461 lines) — Checkpoint gates, deadlines, cursor selection and node release.
  - Public: `decision_card()` (L25), `resolve_checkpoint_target()` (L33), `resolve_checkpoint_map()` (L53), `gate_for_leaf()` (L71), `pause_boundary()` (L78), `external_action()` (L95), ... (+17 more)
- **`src/ergora/autopilot/state/_counterfactual.py`** (172 lines) — Bind the detached package to a single host comparison and its immutable winning archive.
  - Public: `class CheckFailed` (L27), `scope()` (L31), `latest()` (L57), `has_seal()` (L87), `replay()` (L104), `arm_digests()` (L112), ... (+2 more)
- **`src/ergora/autopilot/state/_events.py`** (392 lines) — Ordered, bounded progress events committed to the run database.
  - Public: `leaf_resource_meter()` (L63), `generation()` (L76), `insert()` (L87), `notify()` (L99), `append_event()` (L106), `append_retry_event()` (L128), ... (+7 more)
- **`src/ergora/autopilot/state/_evidence.py`** (82 lines) — Run-owned storage and Task MCP transport for frozen operator evidence.
  - Public: `split_attachment()` (L18), `task_mcp_parts()` (L35), `publish()` (L52), `expand()` (L61)
- **`src/ergora/autopilot/state/_measurement_history.py`** (281 lines) — Read the small shot index against original operation, contract and immutable terminal bytes.
  - Public: `shots()` (L17), `retain_attempt()` (L22), `retained_views()` (L35), `authenticate()` (L62), `index_entry()` (L71), `verify()` (L95), ... (+3 more)
- **`src/ergora/autopilot/state/_measurements.py`** (335 lines) — Reserve a shot under workspace custody and bind its independently observed result.
  - Public: `reserve()` (L69), `active_contract()` (L112), `class MeasurementPending` (L150), `submit()` (L154), `stop()` (L208), `charge_recovery()` (L224), ... (+3 more)
- **`src/ergora/autopilot/state/_owner_receipts.py`** (417 lines) — Bounded coordinator receipts for owner-backed Autopilot runs.
  - Public: `clock_domain()` (L32), `admission_clock()` (L76), `require_manual_final()` (L92), `admit()` (L97), `require_clock()` (L115), `history()` (L120), ... (+6 more)
- **`src/ergora/autopilot/state/_projections.py`** (2008 lines) — Host-projected per-leaf input scoping for reviewer factual manifests and blind problem briefs.
  - Public: `feedback_note_visible_for_reviewer()` (L153), `render_advisory_blocker_lines()` (L165), `split_reviewer_feedback()` (L198), `reviewer_blockers()` (L254), `binding_note()` (L258), `dispatch_notes()` (L267), ... (+44 more)
- **`src/ergora/autopilot/state/_records.py`** (136 lines) — Address a run's database from its frozen artifact directory.
  - Public: `class StaleEpochError` (L21), `retry_stale_epoch()` (L26), `check_stop()` (L38), `database()` (L53), `admission()` (L59), `projection()` (L67), ... (+5 more)
- **`src/ergora/autopilot/state/_rounds.py`** (641 lines) — Bind trial roles and replay immutable Autopilot round archives.
  - Public: `specialist_paths()` (L36), `triage_binding()` (L40), `triage_ready()` (L55), `has_triage_exclusion()` (L72), `report_leaves()` (L76), `admission_coverage()` (L90), ... (+18 more)
- **`src/ergora/autopilot/state/_store.py`** (511 lines) — SQLite run transactions, fencing, stop controls and run directory allocation.
  - Public: `remember_runner_outcome()` (L80), `live_runner_outcome()` (L88), `validate_run_id()` (L102), `runs_dir()` (L108), `run_dir()` (L113), `state_lock()` (L123), ... (+20 more)
- **`src/ergora/autopilot/state/external_ops.py`** (717 lines) — Durable submission, fencing, and resolution of external operations.
  - Public: `class ExternalWaitStoppedError` (L41), `operation_for_attempt()` (L60), `has_unresolved_submission()` (L69), `measurement_journal()` (L81), `class ExternalRequest` (L87), `begin_external_operation_tx()` (L101), ... (+23 more)

## `autopilot/workspace/execution` (7 files, 2,786 lines)

- **`src/ergora/autopilot/workspace/execution/cleanup.py`** (48 lines) — Identity-checked, descriptor-bounded cleanup of materialized trees.
- **`src/ergora/autopilot/workspace/execution/drops.py`** (566 lines) — Bounded discovery, prioritization and race-safe sampling of dropped evidence.
  - Public: `create_round_evidence_dir()` (L51), `round_evidence_dir()` (L74), `unresolved_submission()` (L80), `detect_drop_format()` (L122), `seal_evidence_drops()` (L137), `class CapturedDrop` (L234)
- **`src/ergora/autopilot/workspace/execution/helper.py`** (469 lines) — Bounded repository helper launch, pipe draining and descendant cleanup.
  - Public: `class HelperLimits` (L99)
- **`src/ergora/autopilot/workspace/execution/recovery.py`** (308 lines) — Reconcile abandoned acceptance processes and scratch material before resuming.
  - Public: `grader_cleanup_confirmed()` (L41), `has_pending_acceptance_artifacts()` (L257), `reconcile_run_acceptance_artifacts()` (L268), `reconcile_stopped_writer()` (L287)
- **`src/ergora/autopilot/workspace/execution/rollback.py`** (610 lines) — Verify branch, index and ignored paths and protect abandoned commits through rollback.
  - Public: `class WorkspaceRollbackRequest` (L32), `class RollbackGitResult` (L47), `rollback_intent_path()` (L59), `has_pending_rollback_intent()` (L64), `clear_rollback_intent()` (L69), `verify_workspace_clean_for_admission()` (L277), ... (+5 more)
- **`src/ergora/autopilot/workspace/execution/sandbox.py`** (607 lines) — Isolated acceptance environment, launcher handshake and process lifecycle.
  - Public: `host_script_index()` (L97), `acceptance_profile()` (L101), `host_script_digest()` (L127), `class AcceptanceLaunch` (L164), `acceptance_controls()` (L374), `selected_abi()` (L382), ... (+3 more)
- **`src/ergora/autopilot/workspace/execution/supervision.py`** (178 lines) — Acceptance process ownership, marker-based termination and recovery records.

## `autopilot/workspace/git` (4 files, 1,245 lines)

- **`src/ergora/autopilot/workspace/git/identity.py`** (318 lines) — Workspace authority, locking, path identity and Git observations.
  - Public: `class NoSurvivingWork` (L46), `class CaptureStoppedError` (L50), `class CaptureTimeoutError` (L54), `class CaptureRequest` (L59), `workspace_authorized()` (L78), `workspace_identity()` (L115), ... (+6 more)
- **`src/ergora/autopilot/workspace/git/manifest.py`** (213 lines) — Observe worktree contents and compare the complete manifest with the candidate.
- **`src/ergora/autopilot/workspace/git/objects.py`** (301 lines) — Authenticate Git objects and materialize an isolated acceptance tree.
- **`src/ergora/autopilot/workspace/git/repository.py`** (413 lines) — Isolated repository snapshot publication, reuse and deletion by verified identity.

## `autopilot/workspace/receipts` (6 files, 2,355 lines)

- **`src/ergora/autopilot/workspace/receipts/acceptance.py`** (517 lines) — Host acceptance, post-command observations and durable outcome recording.
  - Public: `seal_verifier_inputs()` (L36), `verify_measurement_evidence()` (L70), `producer_acceptance_passed()` (L124), `producer_acceptance_verdict()` (L130)
- **`src/ergora/autopilot/workspace/receipts/capture.py`** (363 lines) — Observe a writer attempt, run independent acceptance and seal evidence.
  - Public: `capture_round_evidence()` (L247)
- **`src/ergora/autopilot/workspace/receipts/catalog.py`** (171 lines) — Audience-specific, sealed experiment inventories for one Task MCP grant.
  - Public: `classify_provenance()` (L38), `submission_inventory_item()` (L58), `project_experiment_manifest()` (L119), `build_experiment_catalog()` (L124), `classify_evidence_completeness()` (L150)
- **`src/ergora/autopilot/workspace/receipts/evidence.py`** (334 lines) — Publish read-only evidence members and verify their indexed grants.
  - Public: `class EvidenceFile` (L54), `evidence_handles()` (L127), `measurement_manifest()` (L168), `verify_host_summary()` (L203)
- **`src/ergora/autopilot/workspace/receipts/report.py`** (450 lines) — Fit and index bounded review material and structured path inventories.
  - Public: `has_submissions()` (L46), `class DiffSections` (L69), `class GitSummary` (L322), `receipt_binding()` (L401), `workspace_summary()` (L425)
- **`src/ergora/autopilot/workspace/receipts/seal.py`** (520 lines) — Publish sealed captures, recover interrupted outcomes and verify receipts.
  - Public: `class CaptureExpectations` (L375), `recover_and_load_round_capture()` (L403), `inspect_round_capture_readonly()` (L413), `load_verified_round_capture()` (L434), `verify_saved_workspace_capture_matches()` (L498)

## `configuration` (10 files, 2,326 lines)

- **`src/ergora/configuration/bindings.py`** (137 lines) — Validate project layer bindings using their component and domain contracts.
  - Public: `validate_agent_binding()` (L26), `validate_kernel_binding()` (L48), `validate_tracker_binding()` (L61), `development_snapshot()` (L88), `validate_binding()` (L114)
- **`src/ergora/configuration/catalog.py`** (320 lines) — Built-in component descriptions, shared by configuration consumers.
  - Public: `resolve_binding()` (L30), `antigravity_model_effort_info()` (L94), `minimum_effort_model()` (L105), `validate_antigravity_model_effort()` (L117), `tool_effort_spec()` (L144), `binding_effort()` (L149), ... (+4 more)
- **`src/ergora/configuration/document_yaml.py`** (72 lines) — Bounded safe YAML parsing for first-party documents.
  - Public: `load_document_yaml()` (L32)
- **`src/ergora/configuration/projects.py`** (214 lines) — Versioned project ownership and tool choices.
  - Public: `project_output()` (L29), `new_document()` (L41), `create()` (L58), `list_projects()` (L68), `correction_suggestions_enabled()` (L73), `effective_configuration()` (L78), ... (+4 more)
- **`src/ergora/configuration/registration_files.py`** (80 lines) — Validate execution installations and inspect and publish registration files.
  - Public: `validate_installation()` (L12), `registration_paths()` (L19), `registration_io()` (L25)
- **`src/ergora/configuration/registrations.py`** (542 lines) — Unified project registration and recoverable, one-way reference publication.
  - Public: `publication_files()` (L118), `published_project()` (L150), `publication_identity()` (L198), `register()` (L387), `preview_import()` (L480), `apply_import()` (L485), ... (+2 more)
- **`src/ergora/configuration/role_contracts.py`** (14 lines) — Role requirements for project registrations and standalone agent runs.
  - Public: `agent_contract()` (L10)
- **`src/ergora/configuration/routing.py`** (444 lines) — Multi-agent backend & model routing matrix, previews, and atomic switching.
  - Public: `model_family()` (L86), `model_catalog()` (L99), `template_roles()` (L114), `apply_tool_effort()` (L124), `parse_tool_kv()` (L138), `parse_role_spec()` (L151), ... (+6 more)
- **`src/ergora/configuration/validation.py`** (308 lines) — Shared JSON structures; domain checks and content identities stay with their owners.
  - Public: `validate()` (L304)
- **`src/ergora/configuration/verification.py`** (195 lines) — Registration-owned fixed CPU verification check declarations and snapshots.
  - Public: `sha()` (L23), `capacity()` (L27), `require_fields()` (L39), `require_digest()` (L44), `require_check_id()` (L49), `value_bytes()` (L54), ... (+4 more)

## `data/drivers` (3 files, 360 lines)

- **`src/ergora/data/drivers/deepseek.py`** (227 lines) — Runs in the optional pinned SDK environment; no Ergora imports or scheduler.
  - Public: `call_directory()` (L18), `native_history_page()` (L36), `installed_versions()` (L135), `verify_mcp_tools()` (L142), `main()` (L162)
- **`src/ergora/data/drivers/forge.py`** (66 lines) — Fixed-version ForgeKernel API bridge; execute in its own Python environment.
  - Public: `main()` (L17)
- **`src/ergora/data/drivers/mini.py`** (67 lines) — Runs in the optional mini-swe-agent environment; no Ergora imports required.
  - Public: `class ManagedLocalEnvironment` (L17), `main()` (L29)

## `definitions` (8 files, 4,876 lines)

- **`src/ergora/definitions/agents.py`** (112 lines) — Static specialist recipes: verified bundles and an immutable-version library.
  - Public: `response_text()` (L16), `result_schema()` (L22), `validate_result()` (L30), `validate_admission()` (L45), `inspect_bundle()` (L55), `library()` (L62), ... (+7 more)
- **`src/ergora/definitions/bundles.py`** (601 lines) — Verified resource packages and immutable libraries for Agent and Workflow definitions.
  - Public: `read_json()` (L43), `convert_document()` (L50), `resource_changes_from_directory()` (L85), `check_path_spellings()` (L111), `inspect_bundle()` (L121), `shared_skill_sources()` (L176), ... (+2 more)
- **`src/ergora/definitions/evidence_report.py`** (351 lines) — Validate report responses before accepting or replaying an Agent result.
  - Public: `class InvalidEvidenceReportError` (L23), `is_evidence_report_leaf()` (L42), `public_audience_from_task()` (L83), `public_audience_from_initial_context()` (L89), `check_envelope_audience()` (L98), `public_audience_from_input()` (L109), ... (+4 more)
- **`src/ergora/definitions/graph_contracts.py`** (597 lines) — Validate compiled workflow topology and bind semantic roles without runtime dependencies.
  - Public: `response_binding()` (L17), `preset_id()` (L21), `preset_version()` (L27), `preset_leaf_path()` (L33), `has_workspace_permission()` (L42), `has_context_resource()` (L49), ... (+24 more)
- **`src/ergora/definitions/packages.py`** (316 lines) — Exact workflow dependency locks and offline definition installation.
  - Public: `dependency_closure()` (L75), `write_lock()` (L130), `write_preset_lock()` (L135), `sync()` (L285)
- **`src/ergora/definitions/skill_material.py`** (82 lines) — Frozen per-leaf Skill selections and exact prompt framing.
  - Public: `class SkillBindings` (L12), `validate_leaf_targets()` (L22), `rendered_bytes()` (L27), `uri()` (L31), `catalog_line()` (L35), `attachment_text()` (L40), ... (+2 more)
- **`src/ergora/definitions/skills.py`** (355 lines) — Agent Skills assets, content identities and atomic version-head history.
  - Public: `project_selector()` (L25), `parse_leaf_selector()` (L29), `check_optional_references()` (L58), `validate_skill_metadata()` (L65), `metadata()` (L85), `parse_metadata()` (L114), ... (+13 more)
- **`src/ergora/definitions/workflows.py`** (2462 lines) — Static, bounded composition; no model calls, scheduler, or execution authorization.
  - Public: `bundled_skill_ids()` (L167), `preset_bundle_sha256()` (L172), `preset_reference()` (L177), `inspect_preset_catalog()` (L267), `preset_leaf_projections_for_preset()` (L321), `preset_leaf_projections_for_root()` (L381), ... (+53 more)

## `evidence` (7 files, 2,262 lines)

- **`src/ergora/evidence/agent_sources.py`** (242 lines) — Original Agent artifacts and native source records, without invocation authority.
  - Public: `class RunNotFound` (L26), `class ArtifactCapacityError` (L30), `class ArtifactIdentityError` (L34), `observation_failure()` (L38), `sync_descriptor()` (L52), `record()` (L60), ... (+14 more)
- **`src/ergora/evidence/experiments.py`** (227 lines) — Authenticated experiment metadata shared by Task MCP, offline replay and filesystem grants.
  - Public: `experiment_location()` (L24), `roots()` (L33), `sealed_handle()` (L48), `check_audience()` (L58), `class Catalog` (L64), `load_catalog()` (L125), ... (+3 more)
- **`src/ergora/evidence/git_commands.py`** (323 lines) — Collect one-shot Git object commands with proven descendant cleanup.
  - Public: `close_streams()` (L19), `kill_unreaped()` (L26), `wait_unreaped()` (L165), `run()` (L278)
- **`src/ergora/evidence/handoff.py`** (334 lines) — Portable evidence bytes and internal identities; no workflow replay or execution.
  - Public: `outcome_reference_state()` (L48), `create()` (L142), `verify()` (L283), `evidence()` (L288)
- **`src/ergora/evidence/mcp_cleanup.py`** (993 lines) — Bounded MCP audit and original process cleanup evidence.
  - Public: `check_scope_capacity()` (L43), `read_scope()` (L56), `launch_scope()` (L77), `launch_tools()` (L92), `parse_audit_events()` (L171), `verify_cleanup()` (L227), ... (+11 more)
- **`src/ergora/evidence/original_jobs.py`** (118 lines) — Read original Temporal jobs and their registered filesystem receipts.
  - Public: `main()` (L110)
- **`src/ergora/evidence/workspace.py`** (25 lines) — Workspace capture integrity shared by trial and lesson consumers.
  - Public: `capture_complete()` (L4), `evidence_exclusion()` (L17)

## `execution` (7 files, 1,943 lines)

- **`src/ergora/execution/capabilities.py`** (247 lines) — Execution controls observed on the current host.
  - Public: `workspace_scratch()` (L70), `probe_host_workbench()` (L107), `render_host_workbench_lines()` (L142), `acceptance_capability()` (L195), `execution_capability_matrix()` (L211)
- **`src/ergora/execution/fixed_check_jobs.py`** (526 lines) — Original job publication, with a dedicated owner for budgeted native jobs.
  - Public: `ledger()` (L43), `claim()` (L50), `class CandidateCheckJob` (L61), `require_budget_owner()` (L423), `load_job()` (L442), `pending_job()` (L447), ... (+5 more)
- **`src/ergora/execution/fixed_checks.py`** (272 lines) — Run and validate fixed candidate observations inside an admitted native job.
  - Public: `check_adapter()` (L25), `decode_check_request()` (L32), `operation_scope()` (L59), `check_context()` (L65), `check_workspace()` (L71), `read_record()` (L75), ... (+8 more)
- **`src/ergora/execution/process_monitor.py`** (222 lines)
  - Public: `child_environment()` (L26), `mapped_command()` (L61), `snapshot()` (L66), `stop()` (L85), `run()` (L98)
- **`src/ergora/execution/registered.py`** (101 lines)
  - Public: `class Blocked` (L23), `require()` (L27), `read()` (L32), `write()` (L36), `slug()` (L46), `digest()` (L51), ... (+4 more)
- **`src/ergora/execution/sandbox.py`** (194 lines)
  - Public: `container_identity()` (L17), `process_deadline()` (L34), `class Sandbox` (L62)
- **`src/ergora/execution/verification.py`** (381 lines) — Frozen CPU text observations, independent of application state and executors.
  - Public: `validate_readback_source()` (L53), `validate_fixed_check_source()` (L69), `validate_fixed_check_locator()` (L86), `fixed_check_receipt_name()` (L99), `subject()` (L106), `script_input()` (L114), ... (+9 more)

## `graph` (15 files, 4,688 lines)

- **`src/ergora/graph/acceptance_contracts.py`** (180 lines) — Evidence identities, successor obligations, waits and resource releases.
  - Public: `safe_id()` (L42), `validate_human_approval_requirement()` (L46), `evidence_ref_id()` (L53), `validate_evidence_ref()` (L59), `successor_dedup_key()` (L79), `require_same_successor()` (L90), ... (+6 more)
- **`src/ergora/graph/acceptance_projection.py`** (439 lines) — Successor claim commands, owner-verified resource fences, and deterministic acceptance projection.
  - Public: `claim_record_name()` (L29), `claim_intent()` (L33), `validate_claim_command()` (L42), `claim_receipt()` (L95), `require_claim_receipt()` (L128), `verified_readback_resource_releases()` (L159), ... (+1 more)
- **`src/ergora/graph/decision_receipts.py`** (375 lines) — Acceptance contract validation, evidence references, successor intents, and decision commands.
  - Public: `validate_acceptance_contracts()` (L39), `fixed_check_publisher_actor()` (L117), `fixed_check_acceptance_decision()` (L121), `require_assignment_successor()` (L154), `acceptance_record_name()` (L170), `acceptance_intent()` (L174), ... (+3 more)
- **`src/ergora/graph/frozen_plan.py`** (415 lines) — Campaign plan/task/assignment validation, rollover checkpoints, and fixed-check state.
  - Public: `validate_plan()` (L60), `validate_tasks()` (L112), `validate_assignment()` (L215), `rollover_intent()` (L247), `validate_rollover_command()` (L252), `require_rollover_receipt()` (L269), ... (+9 more)
- **`src/ergora/graph/history.py`** (100 lines) — Read existing task graph receipts and authenticate hints to recheck their original job.
  - Public: `inspect()` (L14), `recheck_notice()` (L75)
- **`src/ergora/graph/kernel.py`** (545 lines) — Run ready graph nodes within the original owner's concurrency and admission limits.
  - Public: `concurrency()` (L12), `root_input_port()` (L22), `class WorkflowTool` (L34), `resource_meter()` (L61), `class RoundPlan` (L68), `class RoundControl` (L172), ... (+11 more)
- **`src/ergora/graph/loop.py`** (59 lines) — A bounded decision at the boundary of an acyclic graph body.
  - Public: `class LoopNode` (L9)
- **`src/ergora/graph/receipt_fields.py`** (299 lines) — Core constants, primitive validators, task selectors, and update envelopes for Campaigns.
  - Public: `uuid_text()` (L81), `workflow_id()` (L88), `worker_queue()` (L92), `tasks_by_id()` (L97), `acceptance_contracts_by_id()` (L101), `training_readback_task()` (L105), ... (+28 more)
- **`src/ergora/graph/receipts.py`** (403 lines) — Owned local filesystem persistence and immutable dispatch record store for Campaigns.
  - Public: `operator()` (L58), `read_external_notice_payload()` (L94), `read_plan()` (L98), `class CampaignFiles` (L111)
- **`src/ergora/graph/signed_notice.py`** (55 lines) — Authenticate an original signed GitHub workflow notice for a selected Campaign task.
  - Public: `validate_source()` (L11), `verify_signature()` (L24), `verify_event()` (L36), `authenticate()` (L51)
- **`src/ergora/graph/task_acceptance.py`** (461 lines) — Task acceptance contract, template policies, and shared-queue replay adapter.
  - Public: `evidence_ref_id()` (L25), `command_digest()` (L31), `validate_task_contract()` (L40), `evaluate_launch_fence()` (L51), `validate_decision_command()` (L218), `initial_projection()` (L243), ... (+4 more)
- **`src/ergora/graph/temporal_activities.py`** (401 lines) — Reconstruct readback, notice and recipient activity evidence from pinned history.
- **`src/ergora/graph/temporal_runs.py`** (291 lines) — Verify original Temporal starts, successor lineage and acceptance updates.
  - Public: `memo()` (L37), `read_acceptance_history()` (L50), `original()` (L197), `current()` (L217), `rollover_successor()` (L227)
- **`src/ergora/graph/temporal_tasks.py`** (294 lines) — Correlate task commands with Temporal history and verify their wake lineage.
  - Public: `class FollowupHistoryConflict` (L33), `class WakeHistoryConflict` (L41), `read_task_history()` (L50)
- **`src/ergora/graph/wake_evidence.py`** (371 lines) — Recipient bindings, guarded readback grants, recovery proofs, and original check evidence.
  - Public: `validate_recipient()` (L35), `require_recipient_binding()` (L44), `wake_intent()` (L55), `require_assignment_bindings()` (L61), `require_training_assignment_wait()` (L70), `assignment_intent()` (L84), ... (+17 more)

## `improvement` (19 files, 11,458 lines)

- **`src/ergora/improvement/case_markdown.py`** (45 lines) — Bounded shared-case Markdown decoding for publication and frozen readers.
  - Public: `validate_id()` (L14), `split_front_matter()` (L21), `decode_markdown()` (L29)
- **`src/ergora/improvement/document_corrections.py`** (903 lines) — Explicit correction proposals and once-only edits of one project document.
  - Public: `class NativePreparationConflict` (L52), `availability()` (L73), `read_preview()` (L143), `get_preview()` (L153), `inspect_proposal()` (L165), `prepare()` (L477), ... (+10 more)
- **`src/ergora/improvement/eval_ledger.py`** (815 lines) — Prospective evaluation schedules, one-shot observations and append-only independent judgements.
  - Public: `schedule()` (L205), `workload_sha256()` (L371), `class ReviewSelection` (L418), `verified_run()` (L451), `review_decision()` (L469), `observe()` (L557), ... (+6 more)
- **`src/ergora/improvement/eval_metrics.py`** (140 lines) — Independent estimands for the prospective RSI schedule. Never pool the four populations.
  - Public: `binomial_intervals()` (L29), `summarize()` (L82)
- **`src/ergora/improvement/evaluation.py`** (1805 lines) — Frozen evaluation inputs and candidate-bound evidence, independent of generators.
  - Public: `manifest_sha256()` (L40), `case_input_sha256()` (L56), `split_overlap()` (L60), `register()` (L87), `suite()` (L129), `listing()` (L152), ... (+22 more)
- **`src/ergora/improvement/incident_clusters.py`** (521 lines) — Shared experiment failure signatures, sealed event references and downstream exposure counts.
  - Public: `bounded_lists()` (L35), `matches_outcome()` (L88), `evidence_reference()` (L125), `corroborated()` (L129), `failures()` (L137), `run_fence()` (L165), ... (+12 more)
- **`src/ergora/improvement/kernel.py`** (278 lines) — ForgeKernel campaigns remain native; Ergora records project ownership and evidence.
  - Public: `validate_binding()` (L53), `available()` (L57), `listing()` (L80), `get()` (L86), `create()` (L172), `operate()` (L197), ... (+4 more)
- **`src/ergora/improvement/lessons.py`** (448 lines) — Distill one verified terminal observation and recall bounded historical advice.
  - Public: `allows_zero_token_failure()` (L54), `has_usable_metering()` (L72), `workspace_diagnostic_signals()` (L128), `select_lesson_signal()` (L197), `distill_lessons()` (L320), `neutral_premise_cards()` (L418), ... (+3 more)
- **`src/ergora/improvement/memory.py`** (608 lines) — Project memories are canonical here; ReMe is an optional retrieval projection.
  - Public: `parse_expiry()` (L29), `catalog()` (L54), `records()` (L64), `observation_time()` (L69), `list_active_local()` (L121), `history()` (L127), ... (+19 more)
- **`src/ergora/improvement/research.py`** (592 lines) — Bounded source observations. Web content is evidence, never executable instructions.
  - Public: `validate_request()` (L207), `text_content()` (L219), `get()` (L248), `listing()` (L257), `cancel()` (L264), `proposal()` (L271), ... (+6 more)
- **`src/ergora/improvement/research_gate.py`** (284 lines) — Outbound research policy and local project identifiers. No DNS or network I/O.
  - Public: `source_url()` (L112), `validate_route()` (L122), `validate_observation()` (L136), `check_observation_host()` (L143), `validate_target()` (L150), `admit_research_request()` (L172), ... (+2 more)
- **`src/ergora/improvement/retrospectives.py`** (1043 lines) — Source-bound proposals; original inputs, memory, versions and adoption stay authoritative.
  - Public: `read_baseline_files()` (L125), `prepare()` (L167), `inspect_input()` (L214), `check()` (L280), `export()` (L296), `prepare_memory()` (L327), ... (+14 more)
- **`src/ergora/improvement/rsi_artifacts.py`** (335 lines) — Capture, authenticate and replay pinned RSI artifacts in fresh, owner-bound workspaces.
  - Public: `read_file()` (L21), `class FrozenReplay` (L134), `freeze()` (L142), `authenticate()` (L163), `require_confinement()` (L216), `replay_phase()` (L234), ... (+1 more)
- **`src/ergora/improvement/rsi_custody.py`** (798 lines) — Revision-checked incident decisions and candidate selection in the v2 evidence store.
  - Public: `dismiss_advisory()` (L43), `is_advisory_dismissed()` (L65), `optimization_id()` (L74), `hypothesis_key()` (L86), `reserve_triage()` (L196), `reconcile_optimization()` (L326), ... (+11 more)
- **`src/ergora/improvement/rsi_feedback.py`** (231 lines) — Append-only operator quality evidence tied to verified run snapshots.
  - Public: `inventory()` (L27), `run_ids()` (L31), `check_fences()` (L126), `record()` (L134), `verified()` (L210), `incidents()` (L226)
- **`src/ergora/improvement/rsi_policy.py`** (782 lines) — Milestone cadence and public evaluation suite rules for RSI.
  - Public: `class RsiCadencePolicy` (L38), `check_milestone_rsi_admission()` (L64), `validate_disjoint_public_suite()` (L108), `class ObserverBudget` (L113), `observe()` (L442), `measure_template_trial()` (L567), ... (+1 more)
- **`src/ergora/improvement/shared_cases.py`** (531 lines) — Explicit local case lookup and append-only Markdown publication.
  - Public: `search()` (L261), `default_library_path()` (L293), `normalize_diagnostic_signature()` (L300), `sibling_resource_uri()` (L345), `sibling_pointers()` (L378), `render_sibling_pointers()` (L398), ... (+5 more)
- **`src/ergora/improvement/skill_adoption.py`** (19 lines) — Compare evaluated Skill candidates and explicitly adopt them.
  - Public: `adopt()` (L8)
- **`src/ergora/improvement/template_forge_eval.py`** (1280 lines) — Host-owned workload comparisons, immutable qualification and Step 5B repair replay.
  - Public: `workload_oracle_sha256()` (L37), `class Binding` (L43), `class StagedWorkflow` (L89), `class StagedArm` (L207), `target_objective()` (L269), `class CaseSpec` (L278), ... (+15 more)

## `interfaces` (1 file, 1,815 lines)

- **`src/ergora/interfaces/cli.py`** (1815 lines)
  - Public: `parser()` (L911), `main()` (L1805)

## `interfaces/http` (7 files, 1,483 lines)

- **`src/ergora/interfaces/http/autopilot_http.py`** (324 lines) — HTTP routes for Autopilot profiles, DAG runs, checkpoint decisions, and Supervisor chat.
  - Public: `class AutopilotPayload` (L23), `class SaveProfilePayload` (L27), `class StartRunPayload` (L35), `class AdvanceRunPayload` (L62), `class DecideRunPayload` (L66), `class CheckpointPayload` (L93), ... (+3 more)
- **`src/ergora/interfaces/http/definitions_http.py`** (146 lines) — Agent definition, workflow definition, and composition HTTP routes.
  - Public: `class DefinitionImportPayload` (L16), `class DefinitionRevisionPayload` (L20), `class WorkflowRevisionCheckPayload` (L27), `class DefinitionFilePayload` (L31), `class DefinitionDocumentPayload` (L38), `class CompositionSelectionPayload` (L43), ... (+3 more)
- **`src/ergora/interfaces/http/http_models.py`** (11 lines) — Shared strict request models for the local control-plane HTTP routers.
  - Public: `class Payload` (L6), `class RevisionPayload` (L10)
- **`src/ergora/interfaces/http/improvement_http.py`** (359 lines) — Improvement, retrospective, memory, skill, evaluation, and research HTTP routes.
  - Public: `class HandoffEvidencePayload` (L23), `class RetrospectivePreparePayload` (L29), `class SkillRetrospectivePreparePayload` (L43), `class MemoryRetrospectivePreparePayload` (L49), `class WorkflowRetrospectivePreparePayload` (L54), `class RetrospectiveInputPayload` (L65), ... (+15 more)
- **`src/ergora/interfaces/http/routing_http.py`** (85 lines) — HTTP routes for multi-agent role routing matrix, previews, and atomic switching.
  - Public: `class RoleBindingsPreviewPayload` (L18), `class RoleBindingsApplyPayload` (L27), `enriched_model_catalog()` (L34), `build_routing_router()` (L41)
- **`src/ergora/interfaces/http/sessions_http.py`** (152 lines) — Agent runs, sessions, composition inputs, and kernel HTTP routes.
  - Public: `class CompositionInputPayload` (L20), `class CompositionRunPayload` (L38), `class AgentPayload` (L43), `class AgentContinuePayload` (L56), `class AgentStopPayload` (L64), `class KernelPayload` (L69), ... (+1 more)
- **`src/ergora/interfaces/http/web.py`** (406 lines) — Local control plane. All state transitions use the same application functions as the CLI.
  - Public: `class ProjectPayload` (L52), `class BindingPayload` (L57), `class CorrectionSuggestionsPayload` (L61), `class DoctorPayload` (L66), `class ServicesPayload` (L70), `class RegistrationPayload` (L78), ... (+12 more)

## `interfaces/presentation` (4 files, 1,014 lines)

- **`src/ergora/interfaces/presentation/brand.py`** (84 lines) — Ergora Obsidian Minimal brand palette and Convergent Prism icon metadata.
  - Public: `favicon_svg()` (L53), `animated_brand_svg()` (L58), `brand_payload()` (L63)
- **`src/ergora/interfaces/presentation/command_completion.py`** (565 lines) — Unambiguous prefix command resolution for nested argparse CLIs and slash commands.
  - Public: `class CommandExpansion` (L30), `class CommandResolution` (L39), `class CompletionDiagnostic` (L47), `class CommandCompletionError` (L72), `resolve_command_token()` (L177), `command_options()` (L492), ... (+1 more)
- **`src/ergora/interfaces/presentation/composition_preview.py`** (148 lines) — Read one selected execution path alongside the immutable definition preview.
  - Public: `preview()` (L119)
- **`src/ergora/interfaces/presentation/keybindings.py`** (217 lines) — Configurable keybindings for the Ergora inline TUI and Obsidian Web console.
  - Public: `keybindings_path()` (L117), `validate_overrides()` (L122), `load_keybindings()` (L161), `save_keybindings()` (L176), `reset_keybindings()` (L191), `keybindings_payload()` (L202), ... (+1 more)

## `interfaces/terminal` (8 files, 2,525 lines)

- **`src/ergora/interfaces/terminal/autopilot_args.py`** (305 lines) — Register arguments for the Autopilot workflow commands.
  - Public: `register_autopilot_parser()` (L247)
- **`src/ergora/interfaces/terminal/autopilot_cli.py`** (1248 lines) — CLI subcommands for config-driven Autopilot runs, saved profiles, and Supervisor chat.
  - Public: `class AdmissionFormatLimits` (L35), `format_advisory_blocker_lines()` (L259), `format_admission_lines()` (L284), `group_review_findings()` (L386), `format_run_human()` (L670), `format_stream_event_line()` (L723), ... (+1 more)
- **`src/ergora/interfaces/terminal/cluster_cli.py`** (210 lines) — CLI subcommands for local GPU leases, cluster allocators and read-only remote GitHub tools.
  - Public: `register_cluster_parser()` (L23), `register_github_parser()` (L62), `handle_cluster()` (L94), `handle_github()` (L135), `register_gpu_pool_parser()` (L160), `handle_gpu_pool()` (L186)
- **`src/ergora/interfaces/terminal/exp_cli.py`** (339 lines) — Inspect experiment evidence and manage staged RSI decisions.
  - Public: `register_exp_parser()` (L40), `render_advisory()` (L231), `handle_exp()` (L303), `maybe_emit_advisory()` (L323)
- **`src/ergora/interfaces/terminal/leaf_cli.py`** (43 lines) — Shared admission and execution options for standalone Agent inputs.
  - Public: `add_options()` (L10), `run_input()` (L36)
- **`src/ergora/interfaces/terminal/measurement_provider.py`** (66 lines) — Load an operator-selected measurement client after host workspace admission.
  - Public: `load()` (L36)
- **`src/ergora/interfaces/terminal/review_cli.py`** (258 lines) — Offline review preparation and reporting commands.
  - Public: `register_review_parser()` (L68), `handle_review()` (L214)
- **`src/ergora/interfaces/terminal/routing_cli.py`** (56 lines) — Project role selection for validated bundled workflows and formal templates.
  - Public: `add_filter()` (L10), `add_binding_options()` (L16), `role_matrix()` (L22), `bind_roles()` (L30)

## `interfaces/tui` (6 files, 2,020 lines)

- **`src/ergora/interfaces/tui/_tui_input.py`** (148 lines) — Terminal input syntax, command catalog and results.
  - Public: `class ParsedInput` (L49), `class CommandResult` (L61), `parse_goal_objective()` (L70), `parse_input_line()` (L78), `truncate_output()` (L107), `handle_shell()` (L134)
- **`src/ergora/interfaces/tui/_tui_progress.py`** (247 lines) — Autopilot event snapshots and terminal progress rendering.
  - Public: `snapshot_from_run_and_events()` (L96), `active_supervisor_run()` (L132), `class AutopilotPollCursor` (L142), `fetch_live_autopilot_update()` (L156), `build_autopilot_progress_snapshot()` (L180), `format_autopilot_hud_badge()` (L190), ... (+1 more)
- **`src/ergora/interfaces/tui/_tui_session.py`** (637 lines) — Dispatch terminal commands and render the current session.
  - Public: `class TuiSession` (L48)
- **`src/ergora/interfaces/tui/_tui_state.py`** (342 lines) — Terminal launch options and persisted Goal Lock transitions.
  - Public: `class TuiLaunchConfig` (L20), `class LocalGoalContract` (L46), `class LocalGoalState` (L94), `class GoalLockManager` (L130)
- **`src/ergora/interfaces/tui/tui.py`** (370 lines) — Ergora terminal console with a full-screen interface and a stream fallback.
  - Public: `run_tui()` (L345)
- **`src/ergora/interfaces/tui/ui_cli.py`** (276 lines) — CLI subcommands for Ergora's inline TUI, Obsidian theme, and ergonomic shortcuts.
  - Public: `register_doctor_parser()` (L78), `register_ui_parsers()` (L87), `handle_tui()` (L115), `launch_default_tui()` (L137), `handle_doctor()` (L143), `handle_resume()` (L194), ... (+2 more)

## `issues` (6 files, 1,764 lines)

- **`src/ergora/issues/application.py`** (356 lines) — Project-scoped observations; reading issue text grants no execution authority.
  - Public: `show()` (L62), `remote_candidate()` (L66), `review_link()` (L145), `link_review()` (L156), `capture()` (L220), `snapshots()` (L258), ... (+3 more)
- **`src/ergora/issues/backends.py`** (575 lines) — Issue protocols; each implementation owns its native identity and request paths.
  - Public: `class IssueBackend` (L29), `class GitHubBackend` (L271), `class GitLabBackend` (L477), `for_binding()` (L570)
- **`src/ergora/issues/identity.py`** (109 lines) — Frozen issue origins, usable by the standard-library native input readers.
  - Public: `tracker_identity()` (L18), `validate_snapshot()` (L65), `bind_snapshot()` (L101)
- **`src/ergora/issues/remote_readonly.py`** (207 lines) — Strictly read-only remote GitHub inspection tool built on GitHubBackend.
  - Public: `build_readonly_binding()` (L72), `class GitHubReadOnlyTool` (L102)
- **`src/ergora/issues/snapshots.py`** (70 lines) — Read project-scoped issue snapshots and bind them to exported candidates.
  - Public: `class ExportCandidate` (L14), `exported_source_candidate()` (L27), `validate_digest()` (L49), `snapshot_from_row()` (L54), `snapshot()` (L63)
- **`src/ergora/issues/writebacks.py`** (447 lines) — Explicit candidate writebacks; native observations never replace a send receipt.
  - Public: `prepare()` (L259), `prepare_label()` (L263), `status()` (L327), `send()` (L345), `observe()` (L401), `validate_storage()` (L433)

## `operations` (6 files, 3,176 lines)

- **`src/ergora/operations/backups.py`** (842 lines) — Offline state snapshots; canonical records and their absolute paths stay intact.
  - Public: `info()` (L421), `recovery_scope()` (L523), `verify()` (L714), `create()` (L740), `restore()` (L810)
- **`src/ergora/operations/evidence.py`** (293 lines) — Summarize local telemetry without changing or executing archive contents.
  - Public: `aggregate_evidence()` (L277)
- **`src/ergora/operations/experience.py`** (882 lines) — Bounded read-only experiment evidence and zero-token incident collection.
  - Public: `class Inventory` (L36), `list_runs()` (L59), `cluster_failures()` (L181), `find_observed_cluster()` (L197), `dismiss_advisory()` (L215), `advisory_hint()` (L231), ... (+17 more)
- **`src/ergora/operations/rsi_observability.py`** (480 lines) — Bounded passive observations of original Autopilot runs, including successes.
  - Public: `bucketed_telemetry()` (L418), `trajectory_view()` (L439), `passive_affordance_audit()` (L446)
- **`src/ergora/operations/services.py`** (377 lines) — Explicit local service operations; Supervisor owns process lifetime and logs.
  - Public: `status()` (L94), `local_temporal_recovery()` (L102), `control()` (L182), `logs()` (L321)
- **`src/ergora/operations/tools.py`** (302 lines) — Tool catalog and project readiness; selection never changes the reference runtime.
  - Public: `installation_profiles()` (L28), `describe()` (L32), `catalog()` (L46), `class PublicResearchError` (L121), `public_research_addresses()` (L125), `doctor()` (L261)

## `review` (18 files, 7,023 lines)

- **`src/ergora/review/compaction_index.py`** (578 lines) — Advisory, whole-head Python reachability and structural clones for a frozen review plan.
  - Public: `build_compaction_index()` (L560)
- **`src/ergora/review/compaction_scan.py`** (361 lines) — Source-only compaction observations and ordered reduction of untouched modules.
  - Public: `package()` (L21), `clone_shape()` (L54), `clone()` (L62), `references()` (L71), `qualified_name()` (L147), `resolve_import()` (L152), ... (+7 more)
- **`src/ergora/review/compaction_signals.py`** (390 lines) — Bounded source-only change signals for the compaction index.
  - Public: `class NearClones` (L57), `scope()` (L119), `edits()` (L124), `class TestFakes` (L151), `fields()` (L178), `import_bindings()` (L263), ... (+2 more)
- **`src/ergora/review/dags.py`** (214 lines) — Review dependencies and input port projections for a frozen workflow graph.
  - Public: `require_root_task()` (L9), `class ReviewDAG` (L25)
- **`src/ergora/review/findings.py`** (282 lines) — Interpret engineering review responses without losing dissent or usable siblings.
  - Public: `engineering()` (L16), `is_engineering_review_leaf()` (L20), `engineering_leaf()` (L24), `triaged()` (L29), `triage_locations()` (L33), `triage_rejected()` (L41), ... (+12 more)
- **`src/ergora/review/hotspot_tool.py`** (187 lines) — Run and read the bounded hotspot report against one original local review packet.
  - Public: `render()` (L38), `main()` (L47), `packet_selection()` (L71), `request_from_packet()` (L75), `prepare()` (L88), `run()` (L106), ... (+2 more)
- **`src/ergora/review/hotspots.py`** (511 lines) — Offline pure-stdlib Python diff-hunk AST branch-hotspot analysis for review packets.
  - Public: `score_function_iterative()` (L151), `format_hotspots_json()` (L344), `analyze_review_packet()` (L478)
- **`src/ergora/review/hygiene.py`** (689 lines) — Bounded, source-only Python change analysis and advisory test hygiene.
  - Public: `sanitize_path()` (L40), `normalize_newlines()` (L52), `changed_after_lines()` (L144), `parse_python()` (L157), `parse_error()` (L165), `bounded_tree()` (L174), ... (+17 more)
- **`src/ergora/review/hygiene_signals.py`** (553 lines) — Pure AST checks for the changed scopes in a Python test file.
  - Public: `class Previous` (L20), `class Signals` (L27), `dotted_name()` (L55), `test_signals()` (L532)
- **`src/ergora/review/ledger.py`** (574 lines) — Immutable engineering review observations and explicit cross-candidate dispositions.
  - Public: `adjudication_selectors()` (L81), `normalize_adjudications()` (L103), `parse_adjudication_cli_args()` (L113), `verify_report_ledger()` (L143), `validate_adjudications()` (L148), `with_default_axis()` (L170), ... (+19 more)
- **`src/ergora/review/map_bundle.py`** (101 lines) — Offline cross-slice audit material. Result coverage has no approval authority.
  - Public: `bundle_slices()` (L44)
- **`src/ergora/review/module_shape.py`** (410 lines) — Structural Python observations shared with the diff-scoped compaction index.
  - Public: `wrapper()` (L36), `mangle_prefix()` (L93), `class Shape` (L136), `class Bindings` (L227), `measure()` (L364), `parameter_bundles()` (L382), ... (+1 more)
- **`src/ergora/review/packets.py`** (400 lines) — State-free local source review material; never formal candidate approval.
  - Public: `slice_paths()` (L158), `premise_sha256()` (L212), `slice_binding()` (L225), `result_binding()` (L230), `summary()` (L236), `resolve_commits()` (L261), ... (+7 more)
- **`src/ergora/review/partitions.py`** (531 lines) — Plan advisory review slices from immutable local Git objects.
  - Public: `class ReviewRange` (L32), `plan()` (L383), `plan_with_test_patches()` (L390), `read_plan()` (L454), `prepare_slice()` (L493)
- **`src/ergora/review/preflight.py`** (205 lines) — Offline normalization of operator-supplied review evidence.
  - Public: `security_surface_touched()` (L24), `aggregate()` (L33), `binding()` (L45), `summarize()` (L121), `verify()` (L138), `read()` (L155), ... (+1 more)
- **`src/ergora/review/sources.py`** (122 lines) — Read-only native review observations linked to the original local source packet.
  - Public: `collect()` (L53), `read()` (L87), `inspect()` (L109)
- **`src/ergora/review/tiering.py`** (268 lines) — Deterministic engineering review selection over verified packets and ledger rounds.
  - Public: `bundled()` (L32), `transfer_targets()` (L38), `workflow_label()` (L44), `validate_option()` (L51), `head_changes()` (L70), `analyze_packet_scope()` (L94), ... (+5 more)
- **`src/ergora/review/topology.py`** (647 lines) — Immutable whole-revision inventory, Python dependency projections and advisory health metrics.
  - Public: `git_path()` (L32), `git_path_bytes()` (L37), `source_batches()` (L62), `sources()` (L83), `strongly_connected_components()` (L104), `module_name()` (L128), ... (+13 more)

## `runtime` (4 files, 1,981 lines)

- **`src/ergora/runtime/budget_clock.py`** (99 lines) — Same-boot UTC and elapsed deadlines shared by task and training budgets.
  - Public: `class LeafClock` (L17), `read_clock()` (L57), `authorize()` (L62), `validate()` (L73), `remaining()` (L90)
- **`src/ergora/runtime/fixed_checks.py`** (26 lines) — Verify an observation against its original selected fixed check.
  - Public: `original_check_evidence()` (L11)
- **`src/ergora/runtime/landlock.py`** (1816 lines) — Optional Linux Landlock filesystem isolation and confined acceptance launch.
  - Public: `class LandlockProbe` (L290), `class LandlockPolicy` (L310), `probe_landlock()` (L397), `executable_readonly_roots()` (L480), `build_policy()` (L517), `validate_acceptance_launcher_runtime()` (L636), ... (+12 more)
- **`src/ergora/runtime/plugin_source.py`** (40 lines) — Load a host plugin from the bytes checked by its admission policy.
  - Public: `load_verified_source()` (L26)

## `runtime/gpu` (6 files, 3,295 lines)

- **`src/ergora/runtime/gpu/_cluster_contract.py`** (183 lines) — Shared cluster observation types and bounded command execution.
  - Public: `utc_now()` (L20), `sha256_bytes()` (L24), `validate_timeout()` (L28), `default_run_command()` (L34), `run_safely()` (L43), `validate_identifier()` (L58), ... (+5 more)
- **`src/ergora/runtime/gpu/_cluster_k8s.py`** (263 lines) — Read Kubernetes Job, Pod and namespace quota observations.
  - Public: `class KubernetesAllocator` (L123)
- **`src/ergora/runtime/gpu/_cluster_slurm.py`** (256 lines) — Read Slurm queue, accounting and partition observations.
  - Public: `class SlurmAllocator` (L118)
- **`src/ergora/runtime/gpu/cluster_allocators.py`** (247 lines) — Pluggable read-only multi-cluster resource allocator observation contracts.
  - Public: `default_plugin_directory()` (L45), `discover_allocators()` (L216)
- **`src/ergora/runtime/gpu/gpu_guard.py`** (586 lines) — One original execution owner and one dedicated, single-use local guardian.
  - Public: `class GuardAdmissionRefused` (L37), `run_owned_guard()` (L195), `main()` (L575)
- **`src/ergora/runtime/gpu/gpu_pool.py`** (1760 lines) — Local GPU resource transactions; a resource allocation never authorizes execution.
  - Public: `class PoolUnavailable` (L53), `validate_configuration()` (L326), `validate_lease_selection()` (L342), `guard_source_sha256()` (L363), `runtime_source_sha256()` (L368), `inventory_observation()` (L377), ... (+6 more)

## `runtime/jobs` (7 files, 1,193 lines)

- **`src/ergora/runtime/jobs/__init__.py`** (4 lines)
- **`src/ergora/runtime/jobs/contract.py`** (172 lines) — Commands, provider identities and observations shared by job runners.
  - Public: `validate_label()` (L16), `resource_name()` (L21), `class JobPreparationStopped` (L28), `class DeclaredOutput` (L36), `class JobSpec` (L61), `class JobHandle` (L138), ... (+4 more)
- **`src/ergora/runtime/jobs/isolation.py`** (96 lines) — Qualify filesystem isolation for admission and execution.
  - Public: `supports_blackbox_landlock()` (L52), `class IsolationPaths` (L57), `probe_blackbox_isolation()` (L63), `isolation_command()` (L70)
- **`src/ergora/runtime/jobs/k8s.py`** (351 lines) — Kubernetes batch/v1 Jobs using an optional, explicitly scoped kubectl.
  - Public: `render_manifest()` (L71), `verified_image_digest()` (L154), `class KubernetesJobRunner` (L204)
- **`src/ergora/runtime/jobs/local.py`** (308 lines) — Local process and GPU guard submission with original per-job receipts.
  - Public: `class GpuLease` (L35), `class LocalJobRunner` (L129)
- **`src/ergora/runtime/jobs/local_worker.py`** (247 lines) — Dedicated process owner for one bounded local command.
  - Public: `retry_windows_sharing()` (L20), `publish()` (L35), `class BlackboxCommandSpec` (L110), `blackbox_command()` (L176), `main()` (L205)
- **`src/ergora/runtime/jobs/registry.py`** (15 lines) — Construct a supported job runner with its provider-specific options.
  - Public: `get_job_runner()` (L6)

## `runtime/process` (9 files, 2,439 lines)

- **`src/ergora/runtime/process/detached_spawn.py`** (145 lines) — Keep the spawning thread alive for detached Linux payloads and reclaim abandoned handoffs.
  - Public: `spawn_linux_subreaper_detached()` (L88)
- **`src/ergora/runtime/process/process_identity.py`** (260 lines) — Observe Linux process generations, signal verified leaders and confirm group exit.
  - Public: `verify_peer_uid()` (L17), `observe_process()` (L29), `identity()` (L38), `open_pidfd()` (L53), `send_signal_pidfd()` (L78), `signal_verified_leader_pidfd()` (L94), ... (+2 more)
- **`src/ergora/runtime/process/process_streams.py`** (142 lines) — Bound output observation and inactivity deadlines for supervised commands.
- **`src/ergora/runtime/process/process_tree.py`** (124 lines) — Adopt descendants and reap process groups within a bounded shutdown window.
  - Public: `prepare_supervised()` (L14), `reap_children()` (L107)
- **`src/ergora/runtime/process/processes.py`** (431 lines) — Run bounded commands and persist original launch and cleanup observations.
  - Public: `resolve_program()` (L25), `cancel_supervised()` (L36), `reset_supervised_cancel()` (L42), `run()` (L70)
- **`src/ergora/runtime/process/subreaper.py`** (468 lines) — Bind the Linux wrapper to a pidfd and reconcile startup, STOP and exit status.
  - Public: `pop_linux_subreaper_returncode()` (L23), `spawn_linux_subreaper_process()` (L144), `signal_linux_subreaper_stop()` (L391), `stop_linux_subreaper_process()` (L403)
- **`src/ergora/runtime/process/subreaper_child.py`** (493 lines) — Own the Linux payload, reap orphaned descendants and publish cleanup receipts.
  - Public: `set_parent_death_signal()` (L37)
- **`src/ergora/runtime/process/windows_command.py`** (99 lines) — Assign the waiting Windows child to its Job before releasing command input.
- **`src/ergora/runtime/process/windows_job.py`** (277 lines) — Windows process lifetime ownership shared by commands and source fetches.
  - Public: `class Job` (L38), `spawn_in_process_job()` (L219), `class SyncIoCanceller` (L247)

## `storage` (13 files, 4,658 lines)

- **`src/ergora/storage/artifact_query.py`** (289 lines) — Bounded queries over byte-verified local artifacts.
  - Public: `bounded_integer()` (L41), `select_query_target()` (L231)
- **`src/ergora/storage/artifacts.py`** (361 lines) — Content-addressed external artifacts and verified byte ranges of fixed files.
  - Public: `class EdgeIndexerSpec` (L36), `class ArtifactStore` (L53), `class VerifiedBlockFile` (L139), `handle_digest()` (L161), `validated_handles()` (L165), `class LocalReadOnlyArtifactStore` (L286)
- **`src/ergora/storage/assets.py`** (1143 lines) — Immutable record decoding and bounded file trees with original content identity.
  - Public: `class BundleCapacityError` (L30), `class WindowsReparsePointError` (L34), `check_document_tree()` (L38), `parse_json()` (L52), `observation_bytes()` (L75), `relative_path()` (L100), ... (+28 more)
- **`src/ergora/storage/blobs.py`** (94 lines) — Durable, content-addressed binary artifacts.
  - Public: `put_blob()` (L40), `get_blob()` (L72), `verify_blob()` (L84), `verify_blobs()` (L92)
- **`src/ergora/storage/candidate_exports.py`** (258 lines) — Read original candidate publications and their immutable creation and run receipts.
  - Public: `original_spec()` (L21), `class CandidateRecords` (L49), `creation()` (L153), `show()` (L164), `export_records()` (L183), `export_status()` (L217), ... (+2 more)
- **`src/ergora/storage/cleanup.py`** (159 lines) — Descriptor-relative removal of owned POSIX scratch trees.
  - Public: `remove_tree_at()` (L127)
- **`src/ergora/storage/file_exchange.py`** (190 lines)
  - Public: `class ContractViolation` (L12), `require()` (L16), `identifier()` (L25), `safe_file()` (L30), `read_json()` (L50), `publish()` (L54), ... (+1 more)
- **`src/ergora/storage/git.py`** (604 lines) — Offline, bounded Git objects shared by formal and advisory source readers.
  - Public: `class GitLimits` (L39), `class GitOutput` (L47), `kill_session()` (L60), `drain_bounded()` (L68), `run_bounded()` (L119), `isolated_git_context()` (L217), ... (+10 more)
- **`src/ergora/storage/git_repository.py`** (489 lines) — Resolve trusted Git executables and repository metadata without running Git.
  - Public: `verify_ref_namespace_no_links()` (L316), `verify_worktree_git_dirs()` (L405)
- **`src/ergora/storage/run_context.py`** (62 lines) — Canonical references for frozen Autopilot inputs, shared by persistence and workload identity.
  - Public: `compact_evidence()` (L9), `class ReviewBlob` (L23)
- **`src/ergora/storage/state.py`** (634 lines) — Durable local state shared by the CLI and control plane.
  - Public: `owner_epoch()` (L77), `open_database()` (L86), `unsupported_schema_message()` (L111), `is_transient_sqlite_error()` (L194), `peek_header_ids()` (L242), `tracked_connection()` (L252), ... (+7 more)
- **`src/ergora/storage/urls.py`** (347 lines) — Shared HTTP(S) URL validation, proxy selection and one-hop transport.
  - Public: `is_loopback()` (L27), `class ParsedHttpUrl` (L39), `parse_http_url()` (L96), `is_public_unicast_ip()` (L142), `require_public_host()` (L158), `redact_proxy_url()` (L172), ... (+8 more)
- **`src/ergora/storage/verification_cache.py`** (28 lines) — Transient, context-local reuse of verified facts within one reader invocation.
  - Public: `current()` (L11), `scope()` (L17)
