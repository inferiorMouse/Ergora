# 自动生成代码地图

[English](../../architecture/CODE_MAP.md) · 简体中文 · [模块地图](module-map.md)

> **请勿手工编辑。** 本文件由 `scripts/dev/gen_code_map.py` 基于 `src/ergora/**/*.py` 的 Python AST 确定性生成，并受 `tests/test_repo_governance.py` 门禁校验。
> 新增辅助函数、解析器、CLI 子命令或子系统前，请先核对本图以确认是否已有现成实现。

- **追踪 Python 模块**：`328` 个文件（`107,660` 行）
- **子包列表**：`(root)`, `agents`, `agents/attempts`, `agents/backend_adapters`, `agents/checks`, `agents/mcp`, `agents/repository`, `agents/sessions`, `agents/tools`, `agents/workflows`, `autopilot`, `autopilot/attempts`, `autopilot/coordination`, `autopilot/dispatch`, `autopilot/exports`, `autopilot/inputs`, `autopilot/policy`, `autopilot/prompts`, `autopilot/settlement`, `autopilot/state`, `autopilot/workspace`, `autopilot/workspace/execution`, `autopilot/workspace/git`, `autopilot/workspace/receipts`, `configuration`, `data/drivers`, `definitions`, `evidence`, `execution`, `graph`, `improvement`, `interfaces`, `interfaces/http`, `interfaces/presentation`, `interfaces/terminal`, `interfaces/tui`, `issues`, `operations`, `review`, `runtime`, `runtime/gpu`, `runtime/jobs`, `runtime/process`, `storage`

## `(root)`（4 个文件，33 行）

- **`src/ergora/__init__.py`**（3 行）
- **`src/ergora/__main__.py`**（4 行）
- **`src/ergora/_paths.py`**（7 行）
- **`src/ergora/identity.py`**（19 行）
  - 公开符号：`canonical_json_bytes()` (L7), `canonical_sha256()` (L12), `sha256_bytes()` (L17)

## `agents`（5 个文件，1,521 行）

- **`src/ergora/agents/__init__.py`**（0 行）
- **`src/ergora/agents/candidate_checks.py`**（257 行）
  - 公开符号：`main()` (L251)
- **`src/ergora/agents/review_requests.py`**（486 行）
  - 公开符号：`task_identity()` (L53), `prepare_graph_task()` (L90), `prepare()` (L125), `verify()` (L138), `prepare_finding()` (L235), `report()` (L388)，…（另 1 项）
- **`src/ergora/agents/run_inspection.py`**（353 行）
  - 公开符号：`runs()` (L28), `confirm_original_input()` (L35), `confirm_original_result()` (L50), `inspect_run()` (L208), `output()` (L298)
- **`src/ergora/agents/runs.py`**（425 行）
  - 公开符号：`run_agent()` (L35), `run_input()` (L153), `run_workspace()` (L223)

## `agents/attempts`（5 个文件，1,904 行）

- **`src/ergora/agents/attempts/__init__.py`**（0 行）
- **`src/ergora/agents/attempts/invocation.py`**（1134 行）
  - 公开符号：`validate_stage_timing()` (L147), `write_stage_timing()` (L163), `build_pre_launch_stage_timing()` (L170), `binding_for()` (L889), `validate_binding()` (L895), `executable()` (L899)，…（另 3 项）
- **`src/ergora/agents/attempts/run_admission.py`**（281 行）
  - 公开符号：`check_restricted_permissions()` (L83), `preflight_graph_leaf()` (L217), `check_input()` (L231)
- **`src/ergora/agents/attempts/run_delivery.py`**（332 行）
  - 公开符号：`task_mcp_grant_digest()` (L28), `verified_failed_reads()` (L144), `verify_task_mcp_receipt()` (L171), `verify_rejected_task_mcp_delivery()` (L184), `verify_task_mcp_incomplete_delivery_receipt()` (L190), `reserve_input_wall()` (L270)
- **`src/ergora/agents/attempts/run_records.py`**（157 行）
  - 公开符号：`attempt_artifact_paths()` (L34), `record_interrupted_attempt()` (L120)

## `agents/backend_adapters`（11 个文件，4,208 行）

- **`src/ergora/agents/backend_adapters/__init__.py`**（0 行）
- **`src/ergora/agents/backend_adapters/antigravity.py`**（1719 行）
  - 公开符号：`cleanup_workspace_scratch_dir()` (L652), `class ReadonlyToolAudit` (L1087), `class AntigravityBackend` (L1146)
- **`src/ergora/agents/backend_adapters/base.py`**（350 行）
  - 公开符号：`class ProgressEvent` (L23), `class TokenUsage` (L34), `class ProviderMetrics` (L50), `class AdapterTelemetry` (L91), `token()` (L101), `complete_sum()` (L107)，…（另 6 项）
- **`src/ergora/agents/backend_adapters/claude.py`**（165 行）
  - 公开符号：`class ClaudeCodeBackend` (L41)
- **`src/ergora/agents/backend_adapters/codex.py`**（766 行）
  - 公开符号：`class CodexBackend` (L308)
- **`src/ergora/agents/backend_adapters/command.py`**（29 行）
  - 公开符号：`class CommandBackend` (L9)
- **`src/ergora/agents/backend_adapters/deepseek.py`**（485 行）
  - 公开符号：`class DeepSeekHarnessBackend` (L192), `class DeepSeekCliBackend` (L370)
- **`src/ergora/agents/backend_adapters/headless.py`**（71 行）
  - 公开符号：`read_events()` (L14), `transcript_events()` (L21), `headless_turn()` (L35), `check_headless_cwd()` (L55), `class HeadlessCliBackend` (L60)
- **`src/ergora/agents/backend_adapters/miniswe.py`**（57 行）
  - 公开符号：`class MiniSweBackend` (L14)
- **`src/ergora/agents/backend_adapters/quota.py`**（478 行）
  - 公开符号：`sanitize_excerpt()` (L167), `read_bounded_tail()` (L198), `read_bounded_file()` (L218), `iter_json_lines()` (L234), `match_quota_text()` (L289), `has_diagnostic_payload()` (L317)，…（另 2 项）
- **`src/ergora/agents/backend_adapters/registry.py`**（88 行）
  - 公开符号：`supported_modes()` (L21), `enrich_model_catalog()` (L30), `supports_mode()` (L36), `scoped_mode()` (L41), `for_binding()` (L64), `attach_inference_routing()` (L75)

## `agents/checks`（4 个文件，758 行）

- **`src/ergora/agents/checks/__init__.py`**（0 行）
- **`src/ergora/agents/checks/action_observations.py`**（64 行）
  - 公开符号：`class FixedCheckJobIdentityError` (L10), `class FixedCheckStatus` (L15), `require_identity()` (L28), `register_observer()` (L36), `class ObservationControls` (L41), `observe()` (L47)
- **`src/ergora/agents/checks/active_fixed_check.py`**（436 行）
  - 公开符号：`read_locator()` (L30), `command()` (L60), `run()` (L232), `receipt()` (L379)
- **`src/ergora/agents/checks/check_operations.py`**（258 行）
  - 公开符号：`registered_command()` (L24), `task_fixed_candidate_check()` (L38), `task_fixed_check_proof()` (L50), `register_action_observers()` (L162), `authorize_candidate_check()` (L192), `candidate_check_status()` (L210)，…（另 4 项）

## `agents/mcp`（9 个文件，2,831 行）

- **`src/ergora/agents/mcp/__init__.py`**（0 行）
- **`src/ergora/agents/mcp/artifact_query.py`**（81 行）
  - 公开符号：`class QueryOptions` (L18), `query_artifact()` (L42)
- **`src/ergora/agents/mcp/audit.py`**（420 行）
  - 公开符号：`read_audit()` (L18), `verify_native()` (L34), `same_receipt()` (L45), `verify_preflight()` (L53), `native_receipt()` (L68), `validated_read_range()` (L103)，…（另 4 项）
- **`src/ergora/agents/mcp/paging.py`**（342 行）
  - 公开符号：`class ReadOptions` (L17), `merge_byte_spans()` (L28)
- **`src/ergora/agents/mcp/resources.py`**（276 行）
  - 公开符号：`is_inlined_in_prompt()` (L18), `is_optional_reference()` (L24), `is_required_attachment()` (L43), `repo_resource()` (L129), `remaining_external_slots()` (L162), `context_preview()` (L254)
- **`src/ergora/agents/mcp/scope.py`**（250 行）
  - 公开符号：`check_available()` (L23), `uninlined_skill_attachments()` (L43), `text_only_skill_attachment_remediation()` (L73), `text_only_skill_attachment_diagnostic()` (L114), `scope_resources()` (L141), `scope_tools()` (L177)，…（另 3 项）
- **`src/ergora/agents/mcp/search.py`**（379 行）
  - 公开符号：`class GrepOptions` (L15), `class RepositorySearch` (L235)
- **`src/ergora/agents/mcp/server.py`**（475 行）
  - 公开符号：`launch()` (L25), `serve()` (L342), `probe()` (L420)
- **`src/ergora/agents/mcp/view.py`**（608 行）
  - 公开符号：`class ResourceView` (L31)

## `agents/repository`（6 个文件，2,117 行）

- **`src/ergora/agents/repository/__init__.py`**（0 行）
- **`src/ergora/agents/repository/git_blobs.py`**（314 行）
  - 公开符号：`line_break_count()` (L48)
- **`src/ergora/agents/repository/git_object_store.py`**（544 行）
- **`src/ergora/agents/repository/git_proxy.py`**（587 行）
  - 公开符号：`class GitObjectProxyServer` (L152)
- **`src/ergora/agents/repository/git_worker.py`**（299 行）
- **`src/ergora/agents/repository/repo_views.py`**（373 行）
  - 公开符号：`verify_repo_materialization()` (L121), `repo_view_inventory_paths()` (L213), `class RepoViewOptions` (L223), `materialize_repo_view()` (L340)

## `agents/sessions`（8 个文件，2,137 行）

- **`src/ergora/agents/sessions/__init__.py`**（0 行）
- **`src/ergora/agents/sessions/continuations.py`**（321 行）
  - 公开符号：`continuation_run_id()` (L18), `released_campaign_slot()` (L42), `continuation_receipt()` (L149), `campaign_recipient_receipt()` (L226), `campaign_preclaim_revoked()` (L297)
- **`src/ergora/agents/sessions/job_readback.py`**（273 行）
  - 公开符号：`class CampaignReadback` (L36)
- **`src/ergora/agents/sessions/recipient.py`**（256 行）
  - 公开符号：`class CodexRecipient` (L37)
- **`src/ergora/agents/sessions/recipient_gate.py`**（457 行）
  - 公开符号：`class RecipientBlocked` (L53), `require_supported_recipient()` (L57), `verified_source()` (L62), `check_wake_commands()` (L93), `verified_receipt_recovery()` (L101), `assignment_wait()` (L120)，…（另 7 项）
- **`src/ergora/agents/sessions/session_dispatch.py`**（376 行）
  - 公开符号：`continue_session()` (L121), `stop_session()` (L344)
- **`src/ergora/agents/sessions/session_records.py`**（252 行）
  - 公开符号：`class ObservationLimitError` (L23), `class SessionRejected` (L27), `sessions()` (L221), `inspect_session()` (L237)
- **`src/ergora/agents/sessions/session_worker.py`**（202 行）
  - 公开符号：`session_main()` (L24)

## `agents/tools`（5 个文件，991 行）

- **`src/ergora/agents/tools/__init__.py`**（0 行）
- **`src/ergora/agents/tools/_job_controls.py`**（55 行）
  - 公开符号：`local()` (L10), `failure()` (L36), `reopen()` (L49)
- **`src/ergora/agents/tools/job_gpu.py`**（123 行）
  - 公开符号：`selected_pool()` (L16), `lease()` (L34), `class UnverifiedGpuRelease` (L66), `verify_release()` (L70)
- **`src/ergora/agents/tools/job_tool.py`**（693 行）
  - 公开符号：`is_blackbox()` (L44), `blackbox_identity()` (L48), `attempt_bytes()` (L55), `prepare()` (L87), `artifact_grant_paths()` (L181), `verify_blackbox_output()` (L198)，…（另 7 项）
- **`src/ergora/agents/tools/workflow_tools.py`**（120 行）
  - 公开符号：`operation_identity()` (L17), `resolve()` (L46), `is_read_only_analyzer()` (L53), `catalog_nodes()` (L59), `admit_tools()` (L92)

## `agents/workflows`（13 个文件，3,246 行）

- **`src/ergora/agents/workflows/__init__.py`**（0 行）
- **`src/ergora/agents/workflows/flow_map.py`**（78 行）
  - 公开符号：`class FlowMapBlocked` (L20), `flow_map_producers()` (L28), `validate_flow_map_payload()` (L57)
- **`src/ergora/agents/workflows/graph_bindings.py`**（379 行）
  - 公开符号：`class RoundOptions` (L62), `select_graph_leaf_binding()` (L115), `effective_leaf_model()` (L260), `class BoundRoundOptions` (L340), `bind_round_options()` (L351)
- **`src/ergora/agents/workflows/graph_execution.py`**（511 行）
- **`src/ergora/agents/workflows/graph_followup.py`**（186 行）
- **`src/ergora/agents/workflows/graph_inputs.py`**（403 行）
  - 公开符号：`class PinnedFixedReview` (L34), `bounded_json()` (L84), `leaf_result_schema()` (L121), `class GraphLeafInputs` (L173)
- **`src/ergora/agents/workflows/graph_inspection.py`**（458 行）
  - 公开符号：`inspect_graph()` (L266)
- **`src/ergora/agents/workflows/graph_recovery.py`**（195 行）
- **`src/ergora/agents/workflows/graph_routes.py`**（176 行）
  - 公开符号：`route_decision()` (L21), `choose_agent()` (L31), `check_route_checkpoint()` (L43), `publish_route_record()` (L55), `accept_route_action()` (L76), `selects_follow_up()` (L100)，…（另 3 项）
- **`src/ergora/agents/workflows/graph_verification.py`**（227 行）
  - 公开符号：`check_fixed_read_cutoff()` (L79), `prepare_verification()` (L87), `read_verification()` (L105), `finish_verification()` (L126), `restore_fixed_read()` (L154), `recheck_fixed_read()` (L205)
- **`src/ergora/agents/workflows/graphs.py`**（381 行）
  - 公开符号：`run_graph()` (L66), `resume_graph()` (L175), `recover_leaf()` (L249), `recover()` (L288)
- **`src/ergora/agents/workflows/packaging_consultation.py`**（123 行）
  - 公开符号：`binding()` (L16), `requester_task()` (L57), `class PackagingHandoff` (L68), `request()` (L79), `task()` (L93), `reply()` (L99)，…（另 1 项）
- **`src/ergora/agents/workflows/replay.py`**（129 行）
  - 公开符号：`class ReplayBudget` (L20), `class ReplayRequest` (L28), `run_case()` (L33)

## `autopilot`（3 个文件，1,266 行）

- **`src/ergora/autopilot/__init__.py`**（1 行）
- **`src/ergora/autopilot/handoff.py`**（502 行）
  - 公开符号：`class EvidenceSubmission` (L38), `export_execution_handoff()` (L83), `inspect_handoff()` (L241), `list_handoffs()` (L265), `attach_execution_evidence()` (L302), `verify_evidence_packet()` (L394)，…（另 1 项）
- **`src/ergora/autopilot/supervisor.py`**（763 行）
  - 公开符号：`class OpenSessionOptions` (L64), `class TurnContext` (L75), `validate_session_id()` (L83), `load_session()` (L143), `list_sessions()` (L152), `open_session()` (L186)，…（另 4 项）

## `autopilot/attempts`（8 个文件，2,280 行）

- **`src/ergora/autopilot/attempts/__init__.py`**（0 行）
- **`src/ergora/autopilot/attempts/_agent_receipts.py`**（612 行）
  - 公开符号：`class VerifiedLeafReceipt` (L58), `classify_verdict_token()` (L66), `extract_dict_fields()` (L77), `extract_structured_fields()` (L100), `matches_policy()` (L114), `class InvalidTrialFeedbackError` (L141)，…（另 13 项）
- **`src/ergora/autopilot/attempts/_completion.py`**（388 行）
  - 公开符号：`verify_completed_workspace_leaf()` (L19), `load_admitted_acceptance_command()` (L107), `acceptance_report_matches()` (L130), `producer_acceptance_passed()` (L135), `verify_completed_acceptance_command()` (L164), `verify_report_reviewer_verdicts()` (L210)，…（另 8 项）
- **`src/ergora/autopilot/attempts/_outcomes.py`**（376 行）
  - 公开符号：`class LeafVerificationTarget` (L25), `apply_external_wait()` (L88), `outcome_from_custom_runner()` (L106), `transport_drop()` (L244), `native_transport_drop()` (L248), `inspect_verified_leaf_outcome()` (L348)
- **`src/ergora/autopilot/attempts/_receipts.py`**（27 行）
  - 公开符号：`verify_leaf()` (L9)
- **`src/ergora/autopilot/attempts/_routing.py`**（240 行）
  - 公开符号：`verify_run_binding()` (L26), `class LeafAdmissionRejectionError` (L34), `class LeafTask` (L75), `routing_for_leaf()` (L159), `validate_codex_routing()` (L228)
- **`src/ergora/autopilot/attempts/gpu_job_owner.py`**（62 行）
- **`src/ergora/autopilot/attempts/tool_nodes.py`**（575 行）
  - 公开符号：`class ToolEnded` (L38), `grant_clock()` (L53), `remaining_budget()` (L59), `submit_exploratory_probe()` (L72), `selection()` (L118), `request()` (L125)，…（另 11 项）

## `autopilot/coordination`（5 个文件，5,385 行）

- **`src/ergora/autopilot/coordination/__init__.py`**（0 行）
- **`src/ergora/autopilot/coordination/_incident_projection.py`**（622 行）
  - 公开符号：`class IncidentProjection` (L27), `verify_cancelled()` (L148), `failure_observation()` (L161), `raw_events()` (L206), `interrupted_reads()` (L233), `project_indexed_skills()` (L272)，…（另 10 项）
- **`src/ergora/autopilot/coordination/_scheduler.py`**（2121 行）
  - 公开符号：`extract_leaves()` (L55), `verify_dispatch_leaves()` (L124), `observe_in_flight_for_stop()` (L241), `finalize_stopping_if_idle()` (L268), `refresh_tool_attempts()` (L635), `refresh_workspace_attempts()` (L643)，…（另 7 项）
- **`src/ergora/autopilot/coordination/engine.py`**（1791 行）
  - 公开符号：`bind_start_options()` (L108), `verified_review_history()` (L791), `start_run()` (L1076), `class DistillSynthesisOptions` (L1273), `distill_terminal_lessons()` (L1296), `advance_run()` (L1362)，…（另 14 项）
- **`src/ergora/autopilot/coordination/observer_input.py`**（851 行）
  - 公开符号：`read()` (L167), `read_incident_projection()` (L177), `lesson_evidence()` (L807)

## `autopilot/dispatch`（4 个文件，1,400 行）

- **`src/ergora/autopilot/dispatch/__init__.py`**（0 行）
- **`src/ergora/autopilot/dispatch/_dispatch.py`**（237 行）
  - 公开符号：`prepare_tickets_locked()` (L192)
- **`src/ergora/autopilot/dispatch/_external_wait.py`**（638 行）
  - 公开符号：`cancelled_external_wait()` (L25), `suspend_live()` (L42), `suspend_on_recovery()` (L61), `suspend_entry_on_recovery()` (L87), `class PausedHeadMismatchError` (L98), `verify_paused_workspace_head()` (L102)，…（另 11 项）
- **`src/ergora/autopilot/dispatch/_invocation.py`**（525 行）
  - 公开符号：`execute_dispatch_unlocked()` (L477)

## `autopilot/exports`（6 个文件，1,311 行）

- **`src/ergora/autopilot/exports/__init__.py`**（0 行）
- **`src/ergora/autopilot/exports/_handoff_acceptance.py`**（214 行）
  - 公开符号：`handoff_approval()` (L125)
- **`src/ergora/autopilot/exports/_handoff_evidence.py`**（339 行）
- **`src/ergora/autopilot/exports/_handoff_files.py`**（228 行）
- **`src/ergora/autopilot/exports/_handoff_payloads.py`**（236 行）
- **`src/ergora/autopilot/exports/_handoff_receipts.py`**（294 行）

## `autopilot/inputs`（10 个文件，3,842 行）

- **`src/ergora/autopilot/inputs/__init__.py`**（0 行）
- **`src/ergora/autopilot/inputs/_admission.py`**（641 行）
  - 公开符号：`build_advisory_blocker_item()` (L30), `evaluate_evidence_trust()` (L143), `evaluate_run_evidence_trust()` (L178), `admission_report()` (L206), `frozen_review_requirement()` (L272), `require_unique_leaf_paths()` (L281)，…（另 14 项）
- **`src/ergora/autopilot/inputs/_grants.py`**（221 行）
  - 公开符号：`spilled_context()` (L25), `spilled_evidence()` (L34), `external_context()` (L76), `register_spilled_upstream()` (L95), `verify_spilled_upstream_grants()` (L166), `verify_workspace_artifact_grants()` (L190)
- **`src/ergora/autopilot/inputs/_patches.py`**（275 行）
  - 公开符号：`diff_index()` (L217), `check_workspace_capture_exclusions_for_receipt()` (L252)
- **`src/ergora/autopilot/inputs/_provenance.py`**（587 行）
  - 公开符号：`control_bindings()` (L41), `bind_context()` (L58), `read_admitted_leaf_bindings()` (L66), `declared_leaf_binding()` (L93), `decision_record_details()` (L176), `decision_events()` (L186)，…（另 6 项）
- **`src/ergora/autopilot/inputs/_receipt_inputs.py`**（468 行）
  - 公开符号：`class ReceiptVerificationError` (L28), `response_text()` (L37), `effective_leaf_mode()` (L43), `requires_mcp_receipt()` (L53), `extended_wall_grant()` (L112), `requires_leaf_envelope()` (L129)，…（另 10 项）
- **`src/ergora/autopilot/inputs/_review_rotation.py`**（154 行）
  - 公开符号：`require_allowed_backend()` (L26), `rotate_review_models()` (L105), `achieved_rotation()` (L131), `review_route()` (L138), `review_ledger()` (L145)
- **`src/ergora/autopilot/inputs/_snapshots.py`**（637 行）
  - 公开符号：`class AdmissionSections` (L34), `snapshot_initial_context()` (L559)
- **`src/ergora/autopilot/inputs/_sources.py`**（464 行）
  - 公开符号：`read_repo_text()` (L139), `record_repo_view_ci_dirs()` (L391), `lesson_scope()` (L410), `admission_repo_scope()` (L416), `freeze_repo_view()` (L435)
- **`src/ergora/autopilot/inputs/_views.py`**（395 行）
  - 公开符号：`verify_workspace_repo_ref()` (L101), `class WorkspaceViews` (L136), `is_candidate_reviewer()` (L205), `is_pre_writer_workspace_reader()` (L222), `is_round_planner()` (L231), `class PlanningInputs` (L236)，…（另 2 项）

## `autopilot/policy`（8 个文件，2,765 行）

- **`src/ergora/autopilot/policy/__init__.py`**（0 行）
- **`src/ergora/autopilot/policy/_control_flow.py`**（102 行）
  - 公开符号：`normalize_loop_rule()` (L12), `class InsufficientHeadroom` (L36), `check_headroom()` (L44), `route_schema()` (L53), `revision_target()` (L64), `revision_fields()` (L68)，…（另 2 项）
- **`src/ergora/autopilot/policy/_isolation_hints.py`**（61 行）
  - 公开符号：`worker_warning()` (L30), `record()` (L42), `warn_degraded_isolation()` (L59)
- **`src/ergora/autopilot/policy/_types.py`**（263 行）
  - 公开符号：`class AutopilotConflictError` (L57), `class AutopilotNotFoundError` (L61), `class StartOptions` (L66), `class DecisionOptions` (L100), `class CheckpointOptions` (L121), `class ExecContext` (L131)，…（另 6 项）
- **`src/ergora/autopilot/policy/benchmark.py`**（660 行）
  - 公开符号：`slots()` (L71), `run_slots()` (L75), `measurement_producers()` (L79), `upstream_paths()` (L89), `validate_grant()` (L97), `read_round()` (L174)，…（另 12 项）
- **`src/ergora/autopilot/policy/experiment_cards.py`**（172 行）
  - 公开符号：`format_experiment_cards()` (L108), `validate_ceiling()` (L113), `parse_loop_feedback()` (L130), `parse_experiment_cards()` (L162)
- **`src/ergora/autopilot/policy/profiles.py`**（1235 行）
  - 公开符号：`ensure_safe_dir()` (L175), `validate_profile_name()` (L192), `validate_checkpoint_target()` (L201), `looks_like_credential_key()` (L212), `declared_budget()` (L311), `timeout_ceiling()` (L322)，…（另 23 项）
- **`src/ergora/autopilot/policy/slice_metrics.py`**（272 行）
  - 公开符号：`development_policy()` (L38), `class SliceEndpoints` (L136), `preflight_advisory()` (L166), `change_metrics()` (L208), `current_metrics()` (L234), `budget_exceeded()` (L239)，…（另 2 项）

## `autopilot/prompts`（9 个文件，2,990 行）

- **`src/ergora/autopilot/prompts/__init__.py`**（0 行）
- **`src/ergora/autopilot/prompts/_capacity.py`**（126 行）
  - 公开符号：`compute_leaf_prompt_budget()` (L15), `freeze_packet_diff_delivery_plan()` (L46), `compute_initial_prompt_budgets()` (L77), `prompt_headroom_diagnostics()` (L93), `check_initial_prompt_capacity()` (L112)
- **`src/ergora/autopilot/prompts/_feedback.py`**（318 行）
  - 公开符号：`extract_flow_map_identities()` (L45), `class FlowMapBlockError` (L66), `extract_advisory_blockers_for_leaf()` (L272)
- **`src/ergora/autopilot/prompts/_project_skills.py`**（286 行）
  - 公开符号：`prepare_manifest()` (L265)
- **`src/ergora/autopilot/prompts/_staging.py`**（199 行）
- **`src/ergora/autopilot/prompts/_task_context.py`**（502 行）
  - 公开符号：`verify_settled_workspace_captures_for_leaf()` (L204), `shared_task_prefix()` (L420)
- **`src/ergora/autopilot/prompts/_tasks.py`**（510 行）
  - 公开符号：`build_leaf_task()` (L202), `class OpeningAttempt` (L290), `verify_opening_rendering()` (L305), `verify_leaf_task_prefix()` (L371)
- **`src/ergora/autopilot/prompts/_tickets.py`**（579 行）
  - 公开符号：`leaf_cap_is_binding()` (L33), `compute_leaf_timeouts()` (L39), `remaining_wall_seconds()` (L56), `class TicketBinding` (L264), `bind_tickets()` (L269)
- **`src/ergora/autopilot/prompts/_upstream.py`**（470 行）
  - 公开符号：`render_original_upstream()` (L60), `render_spilled_upstream()` (L104), `format_upstream_evidence()` (L421)

## `autopilot/settlement`（9 个文件，2,725 行）

- **`src/ergora/autopilot/settlement/__init__.py`**（0 行）
- **`src/ergora/autopilot/settlement/_acceptance.py`**（303 行）
  - 公开符号：`build_acceptance_report()` (L232), `incumbent_fields()` (L287), `verified_revision()` (L294)
- **`src/ergora/autopilot/settlement/_decisions.py`**（562 行）
  - 公开符号：`checkpoint_still_gates_pending()` (L21), `checkpoint_scope()` (L49), `release_pending_checkpoint_if_unblocked()` (L80), `apply_final_decision()` (L135), `apply_node_decision()` (L191), `apply_decision()` (L533)
- **`src/ergora/autopilot/settlement/_pauses.py`**（391 行）
  - 公开符号：`quality_facts()` (L176), `pause_at_leaf()` (L315), `pause_for_headroom()` (L386)
- **`src/ergora/autopilot/settlement/_preverify.py`**（355 行）
  - 公开符号：`class PreverifyStaleError` (L24), `preverify_round_workspace_evidence()` (L256), `entry_capture_key()` (L321), `verify_entry_capture()` (L339)
- **`src/ergora/autopilot/settlement/_progression.py`**（341 行）
  - 公开符号：`begin_next_round()` (L71), `finalize_stopped()` (L114), `verify_benchmark_history()` (L163)
- **`src/ergora/autopilot/settlement/_resolution_signals.py`**（154 行）
  - 公开符号：`response_eligible()` (L16), `extract_with_reason()` (L139)
- **`src/ergora/autopilot/settlement/_rollback.py`**（312 行）
- **`src/ergora/autopilot/settlement/_settlement.py`**（307 行）
  - 公开符号：`record_reconciliation()` (L23), `verify_settled_incumbent()` (L144), `finish_round_or_loop()` (L215), `diagnostic_pending()` (L283), `diagnostic_exit()` (L294)

## `autopilot/state`（10 个文件，4,485 行）

- **`src/ergora/autopilot/state/__init__.py`**（0 行）
- **`src/ergora/autopilot/state/_checkpoints.py`**（311 行）
  - 公开符号：`resolve_checkpoint_target()` (L21), `resolve_checkpoint_map()` (L41), `gate_for_leaf()` (L59), `external_action()` (L66), `action_digest()` (L74), `require_action_approval()` (L78)，…（另 11 项）
- **`src/ergora/autopilot/state/_events.py`**（382 行）
  - 公开符号：`leaf_resource_meter()` (L61), `generation()` (L74), `insert()` (L81), `notify()` (L93), `append_event()` (L100), `append_leaf_completed_event()` (L122)，…（另 8 项）
- **`src/ergora/autopilot/state/_evidence.py`**（91 行）
  - 公开符号：`split_attachment()` (L18), `task_mcp_parts()` (L35), `publish()` (L52), `compact()` (L61), `expand()` (L70)
- **`src/ergora/autopilot/state/_owner_receipts.py`**（414 行）
  - 公开符号：`clock_domain()` (L32), `admission_clock()` (L76), `require_manual_final()` (L92), `admit()` (L97), `require_clock()` (L115), `history()` (L120)，…（另 6 项）
- **`src/ergora/autopilot/state/_projections.py`**（1778 行）
  - 公开符号：`feedback_note_visible_for_reviewer()` (L147), `render_advisory_blocker_lines()` (L159), `dispatch_notes()` (L173), `reviewer_feedback_guard()` (L182), `render_factual_tail_lines()` (L193), `render_factual_tail_bytes()` (L212)，…（另 32 项）
- **`src/ergora/autopilot/state/_records.py`**（114 行）
  - 公开符号：`class StaleEpochError` (L21), `retry_stale_epoch()` (L26), `check_stop()` (L38), `database()` (L53), `admission()` (L59), `projection()` (L67)，…（另 3 项）
- **`src/ergora/autopilot/state/_rounds.py`**（427 行）
  - 公开符号：`admission_coverage()` (L30), `blind_paths()` (L41), `trial_slots()` (L59), `incumbent_at()` (L71), `stagnation_advisory()` (L120), `experiment_ledger()` (L139)，…（另 6 项）
- **`src/ergora/autopilot/state/_store.py`**（489 行）
  - 公开符号：`remember_runner_outcome()` (L70), `live_runner_outcome()` (L78), `validate_run_id()` (L92), `runs_dir()` (L98), `run_dir()` (L103), `state_lock()` (L113)，…（另 20 项）
- **`src/ergora/autopilot/state/external_ops.py`**（479 行）
  - 公开符号：`class ExternalWaitStoppedError` (L37), `operation_for_attempt()` (L56), `class ExternalRequest` (L65), `begin_external_operation()` (L108), `job_handle()` (L137), `bind_external_handle()` (L156)，…（另 11 项）

## `autopilot/workspace`（1 个文件，0 行）

- **`src/ergora/autopilot/workspace/__init__.py`**（0 行）

## `autopilot/workspace/execution`（8 个文件，2,556 行）

- **`src/ergora/autopilot/workspace/execution/__init__.py`**（0 行）
- **`src/ergora/autopilot/workspace/execution/cleanup.py`**（48 行）
- **`src/ergora/autopilot/workspace/execution/drops.py`**（548 行）
  - 公开符号：`create_round_evidence_dir()` (L47), `round_evidence_dir()` (L70), `carry_forward_evidence_drops()` (L122)
- **`src/ergora/autopilot/workspace/execution/helper.py`**（469 行）
  - 公开符号：`class HelperLimits` (L99)
- **`src/ergora/autopilot/workspace/execution/recovery.py`**（298 行）
  - 公开符号：`has_pending_acceptance_artifacts()` (L247), `reconcile_run_acceptance_artifacts()` (L258), `reconcile_stopped_writer()` (L277)
- **`src/ergora/autopilot/workspace/execution/rollback.py`**（594 行）
  - 公开符号：`class WorkspaceRollbackRequest` (L32), `class RollbackGitResult` (L47), `rollback_intent_path()` (L59), `has_pending_rollback_intent()` (L64), `clear_rollback_intent()` (L69), `verify_workspace_clean_for_admission()` (L277)，…（另 4 项）
- **`src/ergora/autopilot/workspace/execution/sandbox.py`**（421 行）
  - 公开符号：`class AcceptanceLaunch` (L92), `probe_acceptance_host_sandbox()` (L227), `should_skip_candidate_git_for_acceptance()` (L234)
- **`src/ergora/autopilot/workspace/execution/supervision.py`**（178 行）

## `autopilot/workspace/git`（5 个文件，1,244 行）

- **`src/ergora/autopilot/workspace/git/__init__.py`**（0 行）
- **`src/ergora/autopilot/workspace/git/identity.py`**（318 行）
  - 公开符号：`class NoSurvivingWork` (L47), `class CaptureStoppedError` (L51), `class CaptureTimeoutError` (L55), `class CaptureRequest` (L60), `workspace_authorized()` (L79), `workspace_identity()` (L116)，…（另 5 项）
- **`src/ergora/autopilot/workspace/git/manifest.py`**（213 行）
- **`src/ergora/autopilot/workspace/git/objects.py`**（298 行）
- **`src/ergora/autopilot/workspace/git/repository.py`**（415 行）

## `autopilot/workspace/receipts`（6 个文件，1,794 行）

- **`src/ergora/autopilot/workspace/receipts/__init__.py`**（0 行）
- **`src/ergora/autopilot/workspace/receipts/acceptance.py`**（287 行）
- **`src/ergora/autopilot/workspace/receipts/capture.py`**（404 行）
  - 公开符号：`capture_round_evidence()` (L213), `render_workspace_receipt_lines()` (L342)
- **`src/ergora/autopilot/workspace/receipts/evidence.py`**（231 行）
  - 公开符号：`evidence_handles()` (L106)
- **`src/ergora/autopilot/workspace/receipts/report.py`**（393 行）
  - 公开符号：`class DiffSections` (L62), `class GitSummary` (L295), `receipt_binding()` (L372)
- **`src/ergora/autopilot/workspace/receipts/seal.py`**（479 行）
  - 公开符号：`class CaptureExpectations` (L337), `recover_and_load_round_capture()` (L364), `inspect_round_capture_readonly()` (L374), `load_verified_round_capture()` (L395), `verify_saved_workspace_capture_matches()` (L457)

## `configuration`（11 个文件，2,284 行）

- **`src/ergora/configuration/__init__.py`**（0 行）
- **`src/ergora/configuration/bindings.py`**（136 行）
  - 公开符号：`validate_agent_binding()` (L26), `validate_kernel_binding()` (L47), `validate_tracker_binding()` (L60), `development_snapshot()` (L87), `validate_binding()` (L113)
- **`src/ergora/configuration/catalog.py`**（294 行）
  - 公开符号：`resolve_binding()` (L30), `antigravity_model_effort_info()` (L90), `minimum_effort_model()` (L101), `validate_antigravity_model_effort()` (L113), `tool_effort_spec()` (L140), `switched_minimum_effort()` (L225)，…（另 2 项）
- **`src/ergora/configuration/document_yaml.py`**（72 行）
  - 公开符号：`load_document_yaml()` (L32)
- **`src/ergora/configuration/projects.py`**（209 行）
  - 公开符号：`project_output()` (L29), `new_document()` (L41), `create()` (L58), `list_projects()` (L68), `effective_configuration()` (L73), `native_authority_revision()` (L97)，…（另 3 项）
- **`src/ergora/configuration/registration_files.py`**（80 行）
  - 公开符号：`validate_installation()` (L12), `registration_paths()` (L19), `registration_io()` (L25)
- **`src/ergora/configuration/registrations.py`**（542 行）
  - 公开符号：`publication_files()` (L118), `published_project()` (L150), `publication_identity()` (L198), `register()` (L387), `preview_import()` (L480), `apply_import()` (L485)，…（另 2 项）
- **`src/ergora/configuration/role_contracts.py`**（14 行）
  - 公开符号：`agent_contract()` (L10)
- **`src/ergora/configuration/routing.py`**（434 行）
  - 公开符号：`model_family()` (L80), `model_catalog()` (L93), `template_roles()` (L108), `apply_tool_effort()` (L118), `parse_tool_kv()` (L132), `parse_role_spec()` (L145)，…（另 6 项）
- **`src/ergora/configuration/validation.py`**（308 行）
  - 公开符号：`validate()` (L304)
- **`src/ergora/configuration/verification.py`**（195 行）
  - 公开符号：`sha()` (L23), `capacity()` (L27), `require_fields()` (L39), `require_digest()` (L44), `require_check_id()` (L49), `value_bytes()` (L54)，…（另 4 项）

## `data/drivers`（3 个文件，357 行）

- **`src/ergora/data/drivers/deepseek.py`**（224 行）
  - 公开符号：`call_directory()` (L18), `native_history_page()` (L36), `installed_versions()` (L135), `verify_mcp_tools()` (L142), `main()` (L162)
- **`src/ergora/data/drivers/forge.py`**（66 行）
  - 公开符号：`main()` (L17)
- **`src/ergora/data/drivers/mini.py`**（67 行）
  - 公开符号：`class ManagedLocalEnvironment` (L17), `main()` (L29)

## `definitions`（8 个文件，4,375 行）

- **`src/ergora/definitions/__init__.py`**（0 行）
- **`src/ergora/definitions/agents.py`**（103 行）
  - 公开符号：`result_schema()` (L13), `validate_result()` (L21), `validate_admission()` (L36), `inspect_bundle()` (L46), `library()` (L53), `import_bundle()` (L58)，…（另 6 项）
- **`src/ergora/definitions/bundles.py`**（601 行）
  - 公开符号：`read_json()` (L43), `convert_document()` (L50), `resource_changes_from_directory()` (L85), `check_path_spellings()` (L111), `inspect_bundle()` (L121), `shared_skill_sources()` (L176)，…（另 2 项）
- **`src/ergora/definitions/graph_contracts.py`**（512 行）
  - 公开符号：`preset_id()` (L13), `preset_version()` (L19), `preset_leaf_path()` (L25), `has_workspace_permission()` (L34), `has_context_resource()` (L41), `workflow_identity()` (L51)，…（另 19 项）
- **`src/ergora/definitions/packages.py`**（316 行）
  - 公开符号：`dependency_closure()` (L75), `write_lock()` (L130), `write_preset_lock()` (L135), `sync()` (L285)
- **`src/ergora/definitions/skill_material.py`**（77 行）
  - 公开符号：`class SkillBindings` (L12), `rendered_bytes()` (L22), `uri()` (L26), `catalog_line()` (L30), `attachment_text()` (L35), `render_resource()` (L45)，…（另 1 项）
- **`src/ergora/definitions/skills.py`**（326 行）
  - 公开符号：`project_selector()` (L25), `parse_leaf_selector()` (L29), `check_optional_references()` (L58), `validate_skill_metadata()` (L65), `metadata()` (L85), `parse_metadata()` (L114)，…（另 12 项）
- **`src/ergora/definitions/workflows.py`**（2440 行）
  - 公开符号：`bundled_skill_ids()` (L167), `preset_bundle_sha256()` (L172), `preset_reference()` (L177), `inspect_preset_catalog()` (L267), `preset_leaf_projections_for_preset()` (L305), `preset_leaf_projections_for_root()` (L365)，…（另 52 项）

## `evidence`（7 个文件，2,002 行）

- **`src/ergora/evidence/__init__.py`**（0 行）
- **`src/ergora/evidence/agent_sources.py`**（242 行）
  - 公开符号：`class RunNotFound` (L26), `class ArtifactCapacityError` (L30), `class ArtifactIdentityError` (L34), `observation_failure()` (L38), `sync_descriptor()` (L52), `record()` (L60)，…（另 14 项）
- **`src/ergora/evidence/git_commands.py`**（322 行）
  - 公开符号：`close_streams()` (L19), `kill_unreaped()` (L26), `wait_unreaped()` (L165), `run()` (L278)
- **`src/ergora/evidence/handoff.py`**（334 行）
  - 公开符号：`outcome_reference_state()` (L48), `create()` (L142), `verify()` (L283), `evidence()` (L288)
- **`src/ergora/evidence/mcp_cleanup.py`**（979 行）
  - 公开符号：`check_scope_capacity()` (L41), `read_scope()` (L54), `launch_scope()` (L75), `launch_tools()` (L89), `parse_audit_events()` (L166), `verify_cleanup()` (L222)，…（另 11 项）
- **`src/ergora/evidence/original_jobs.py`**（117 行）
  - 公开符号：`main()` (L109)
- **`src/ergora/evidence/workspace.py`**（8 行）
  - 公开符号：`capture_complete()` (L4)

## `execution`（8 个文件，1,753 行）

- **`src/ergora/execution/__init__.py`**（0 行）
- **`src/ergora/execution/capabilities.py`**（60 行）
  - 公开符号：`execution_capability_matrix()` (L27)
- **`src/ergora/execution/fixed_check_jobs.py`**（525 行）
  - 公开符号：`ledger()` (L42), `claim()` (L49), `class CandidateCheckJob` (L60), `require_budget_owner()` (L422), `load_job()` (L441), `pending_job()` (L446)，…（另 5 项）
- **`src/ergora/execution/fixed_checks.py`**（274 行）
  - 公开符号：`check_adapter()` (L25), `decode_check_request()` (L32), `operation_scope()` (L59), `check_context()` (L65), `check_workspace()` (L71), `read_record()` (L75)，…（另 8 项）
- **`src/ergora/execution/process_monitor.py`**（222 行）
  - 公开符号：`child_environment()` (L26), `mapped_command()` (L61), `snapshot()` (L66), `stop()` (L85), `run()` (L98)
- **`src/ergora/execution/registered.py`**（101 行）
  - 公开符号：`class Blocked` (L23), `require()` (L27), `read()` (L32), `write()` (L36), `slug()` (L46), `digest()` (L51)，…（另 4 项）
- **`src/ergora/execution/sandbox.py`**（194 行）
  - 公开符号：`container_identity()` (L17), `process_deadline()` (L34), `class Sandbox` (L62)
- **`src/ergora/execution/verification.py`**（377 行）
  - 公开符号：`validate_readback_source()` (L53), `validate_fixed_check_source()` (L69), `validate_fixed_check_locator()` (L86), `fixed_check_receipt_name()` (L99), `subject()` (L106), `script_input()` (L114)，…（另 8 项）

## `graph`（16 个文件，4,704 行）

- **`src/ergora/graph/__init__.py`**（0 行）
- **`src/ergora/graph/acceptance_contracts.py`**（192 行）
  - 公开符号：`safe_id()` (L42), `sha256()` (L46), `nonblank_text()` (L50), `git_oid()` (L54), `validate_human_approval_requirement()` (L58), `evidence_ref_id()` (L65)，…（另 9 项）
- **`src/ergora/graph/acceptance_projection.py`**（439 行）
  - 公开符号：`claim_record_name()` (L29), `claim_intent()` (L33), `validate_claim_command()` (L42), `claim_receipt()` (L95), `require_claim_receipt()` (L128), `verified_readback_resource_releases()` (L159)，…（另 1 项）
- **`src/ergora/graph/decision_receipts.py`**（376 行）
  - 公开符号：`validate_acceptance_contracts()` (L40), `fixed_check_publisher_actor()` (L118), `fixed_check_acceptance_decision()` (L122), `require_assignment_successor()` (L155), `acceptance_record_name()` (L171), `acceptance_intent()` (L175)，…（另 3 项）
- **`src/ergora/graph/frozen_plan.py`**（415 行）
  - 公开符号：`validate_plan()` (L60), `validate_tasks()` (L112), `validate_assignment()` (L215), `rollover_intent()` (L247), `validate_rollover_command()` (L252), `require_rollover_receipt()` (L269)，…（另 9 项）
- **`src/ergora/graph/history.py`**（100 行）
  - 公开符号：`inspect()` (L14), `recheck_notice()` (L75)
- **`src/ergora/graph/kernel.py`**（545 行）
  - 公开符号：`concurrency()` (L12), `root_input_port()` (L22), `class WorkflowTool` (L34), `resource_meter()` (L61), `class RoundPlan` (L68), `class RoundControl` (L172)，…（另 11 项）
- **`src/ergora/graph/loop.py`**（59 行）
  - 公开符号：`class LoopNode` (L9)
- **`src/ergora/graph/receipt_fields.py`**（302 行）
  - 公开符号：`uuid_text()` (L84), `workflow_id()` (L91), `worker_queue()` (L95), `tasks_by_id()` (L100), `acceptance_contracts_by_id()` (L104), `training_readback_task()` (L108)，…（另 28 项）
- **`src/ergora/graph/receipts.py`**（403 行）
  - 公开符号：`operator()` (L58), `read_external_notice_payload()` (L94), `read_plan()` (L98), `class CampaignFiles` (L111)
- **`src/ergora/graph/signed_notice.py`**（55 行）
  - 公开符号：`validate_source()` (L11), `verify_signature()` (L24), `verify_event()` (L36), `authenticate()` (L51)
- **`src/ergora/graph/task_acceptance.py`**（461 行）
  - 公开符号：`evidence_ref_id()` (L25), `command_digest()` (L31), `validate_task_contract()` (L40), `evaluate_launch_fence()` (L51), `validate_decision_command()` (L218), `initial_projection()` (L243)，…（另 4 项）
- **`src/ergora/graph/temporal_activities.py`**（401 行）
- **`src/ergora/graph/temporal_runs.py`**（291 行）
  - 公开符号：`memo()` (L37), `read_acceptance_history()` (L50), `original()` (L197), `current()` (L217), `rollover_successor()` (L227)
- **`src/ergora/graph/temporal_tasks.py`**（294 行）
  - 公开符号：`class FollowupHistoryConflict` (L33), `class WakeHistoryConflict` (L41), `read_task_history()` (L50)
- **`src/ergora/graph/wake_evidence.py`**（371 行）
  - 公开符号：`validate_recipient()` (L35), `require_recipient_binding()` (L44), `wake_intent()` (L55), `require_assignment_bindings()` (L61), `require_training_assignment_wait()` (L70), `assignment_intent()` (L84)，…（另 17 项）

## `improvement`（17 个文件，7,648 行）

- **`src/ergora/improvement/__init__.py`**（0 行）
- **`src/ergora/improvement/case_markdown.py`**（45 行）
  - 公开符号：`validate_id()` (L14), `split_front_matter()` (L21), `decode_markdown()` (L29)
- **`src/ergora/improvement/document_corrections.py`**（902 行）
  - 公开符号：`class NativePreparationConflict` (L51), `availability()` (L72), `read_preview()` (L142), `get_preview()` (L152), `inspect_proposal()` (L164), `prepare()` (L476)，…（另 10 项）
- **`src/ergora/improvement/evaluation.py`**（1002 行）
  - 公开符号：`manifest_sha256()` (L26), `case_input_sha256()` (L42), `split_overlap()` (L46), `register()` (L73), `suite()` (L115), `listing()` (L138)，…（另 14 项）
- **`src/ergora/improvement/incident_clusters.py`**（444 行）
  - 公开符号：`bounded_lists()` (L31), `matches_outcome()` (L84), `evidence_reference()` (L121), `corroborated()` (L125), `failures()` (L133), `incident_key()` (L161)，…（另 7 项）
- **`src/ergora/improvement/kernel.py`**（278 行）
  - 公开符号：`validate_binding()` (L53), `available()` (L57), `listing()` (L80), `get()` (L86), `create()` (L172), `operate()` (L197)，…（另 4 项）
- **`src/ergora/improvement/lessons.py`**（417 行）
  - 公开符号：`allows_zero_token_failure()` (L54), `has_usable_metering()` (L72), `workspace_diagnostic_signals()` (L128), `select_lesson_signal()` (L193), `distill_lessons()` (L318), `text_for_backend()` (L395)，…（另 1 项）
- **`src/ergora/improvement/memory.py`**（608 行）
  - 公开符号：`parse_expiry()` (L29), `catalog()` (L54), `records()` (L64), `observation_time()` (L69), `list_active_local()` (L121), `history()` (L127)，…（另 19 项）
- **`src/ergora/improvement/research.py`**（559 行）
  - 公开符号：`validate_request()` (L205), `text_content()` (L239), `get()` (L255), `listing()` (L264), `cancel()` (L271), `proposal()` (L278)，…（另 5 项）
- **`src/ergora/improvement/research_gate.py`**（275 行）
  - 公开符号：`source_url()` (L112), `validate_route()` (L122), `validate_observation()` (L134), `check_observation_host()` (L141), `validate_target()` (L148), `admit_research_request()` (L168)，…（另 2 项）
- **`src/ergora/improvement/retrospectives.py`**（783 行）
  - 公开符号：`read_baseline_files()` (L124), `prepare()` (L166), `inspect_input()` (L213), `check()` (L279), `export()` (L295), `prepare_memory()` (L326)，…（另 8 项）
- **`src/ergora/improvement/rsi_artifacts.py`**（328 行）
  - 公开符号：`read_file()` (L21), `class FrozenReplay` (L134), `freeze()` (L142), `authenticate()` (L163), `require_confinement()` (L216), `replay_phase()` (L227)，…（另 1 项）
- **`src/ergora/improvement/rsi_custody.py`**（701 行）
  - 公开符号：`dismiss_advisory()` (L43), `is_advisory_dismissed()` (L56), `optimization_id()` (L65), `hypothesis_key()` (L77), `reserve_triage()` (L169), `reconcile_optimization()` (L297)，…（另 10 项）
- **`src/ergora/improvement/rsi_feedback.py`**（224 行）
  - 公开符号：`inventory()` (L27), `check_fences()` (L119), `record()` (L127), `verified()` (L203), `incidents()` (L219)
- **`src/ergora/improvement/rsi_policy.py`**（660 行）
  - 公开符号：`class RsiCadencePolicy` (L36), `check_milestone_rsi_admission()` (L62), `validate_disjoint_public_suite()` (L106), `class ObserverBudget` (L111), `observe()` (L332), `measure_template_trial()` (L443)，…（另 1 项）
- **`src/ergora/improvement/shared_cases.py`**（403 行）
  - 公开符号：`search()` (L263), `lesson_draft()` (L282), `applicable_lesson_cards()` (L299), `show()` (L312), `publication_lock()` (L345), `publish()` (L362)
- **`src/ergora/improvement/skill_adoption.py`**（19 行）
  - 公开符号：`adopt()` (L8)

## `interfaces`（2 个文件，1,791 行）

- **`src/ergora/interfaces/__init__.py`**（0 行）
- **`src/ergora/interfaces/cli.py`**（1791 行）
  - 公开符号：`parser()` (L852), `main()` (L1781)

## `interfaces/http`（8 个文件，1,467 行）

- **`src/ergora/interfaces/http/__init__.py`**（0 行）
- **`src/ergora/interfaces/http/autopilot_http.py`**（304 行）
  - 公开符号：`class AutopilotPayload` (L23), `class SaveProfilePayload` (L27), `class StartRunPayload` (L35), `class AdvanceRunPayload` (L59), `class DecideRunPayload` (L63), `class CheckpointPayload` (L76)，…（另 3 项）
- **`src/ergora/interfaces/http/definitions_http.py`**（146 行）
  - 公开符号：`class DefinitionImportPayload` (L16), `class DefinitionRevisionPayload` (L20), `class WorkflowRevisionCheckPayload` (L27), `class DefinitionFilePayload` (L31), `class DefinitionDocumentPayload` (L38), `class CompositionSelectionPayload` (L43)，…（另 3 项）
- **`src/ergora/interfaces/http/http_models.py`**（11 行）
  - 公开符号：`class Payload` (L6), `class RevisionPayload` (L10)
- **`src/ergora/interfaces/http/improvement_http.py`**（359 行）
  - 公开符号：`class HandoffEvidencePayload` (L23), `class RetrospectivePreparePayload` (L29), `class SkillRetrospectivePreparePayload` (L43), `class MemoryRetrospectivePreparePayload` (L49), `class WorkflowRetrospectivePreparePayload` (L54), `class RetrospectiveInputPayload` (L65)，…（另 15 项）
- **`src/ergora/interfaces/http/routing_http.py`**（85 行）
  - 公开符号：`class RoleBindingsPreviewPayload` (L18), `class RoleBindingsApplyPayload` (L27), `enriched_model_catalog()` (L34), `build_routing_router()` (L41)
- **`src/ergora/interfaces/http/sessions_http.py`**（149 行）
  - 公开符号：`class CompositionInputPayload` (L19), `class CompositionRunPayload` (L36), `class AgentPayload` (L41), `class AgentContinuePayload` (L53), `class AgentStopPayload` (L61), `class KernelPayload` (L66)，…（另 1 项）
- **`src/ergora/interfaces/http/web.py`**（413 行）
  - 公开符号：`build_ui_router()` (L51), `class ProjectPayload` (L66), `class BindingPayload` (L71), `class CorrectionSuggestionsPayload` (L75), `class DoctorPayload` (L80), `class ServicesPayload` (L84)，…（另 13 项）

## `interfaces/presentation`（5 个文件，1,014 行）

- **`src/ergora/interfaces/presentation/__init__.py`**（0 行）
- **`src/ergora/interfaces/presentation/brand.py`**（84 行）
  - 公开符号：`favicon_svg()` (L53), `animated_brand_svg()` (L58), `brand_payload()` (L63)
- **`src/ergora/interfaces/presentation/command_completion.py`**（565 行）
  - 公开符号：`class CommandExpansion` (L30), `class CommandResolution` (L39), `class CompletionDiagnostic` (L47), `class CommandCompletionError` (L72), `resolve_command_token()` (L177), `command_options()` (L492)，…（另 1 项）
- **`src/ergora/interfaces/presentation/composition_preview.py`**（148 行）
  - 公开符号：`preview()` (L119)
- **`src/ergora/interfaces/presentation/keybindings.py`**（217 行）
  - 公开符号：`keybindings_path()` (L117), `validate_overrides()` (L122), `load_keybindings()` (L161), `save_keybindings()` (L176), `reset_keybindings()` (L191), `keybindings_payload()` (L202)，…（另 1 项）

## `interfaces/terminal`（6 个文件，2,113 行）

- **`src/ergora/interfaces/terminal/__init__.py`**（0 行）
- **`src/ergora/interfaces/terminal/autopilot_cli.py`**（1346 行）
  - 公开符号：`class AdmissionFormatLimits` (L32), `format_advisory_blocker_lines()` (L264), `format_admission_lines()` (L289), `group_review_findings()` (L389), `format_run_human()` (L607), `format_stream_event_line()` (L651)，…（另 2 项）
- **`src/ergora/interfaces/terminal/cluster_cli.py`**（204 行）
  - 公开符号：`register_cluster_parser()` (L23), `register_remote_github_parser()` (L62), `handle_cluster()` (L95), `handle_remote_github()` (L136), `register_gpu_pool_parser()` (L161), `handle_gpu_pool()` (L180)
- **`src/ergora/interfaces/terminal/exp_cli.py`**（287 行）
  - 公开符号：`register_exp_parser()` (L33), `render_advisory()` (L171), `write_all()` (L233), `handle_exp()` (L251), `maybe_emit_advisory()` (L271)
- **`src/ergora/interfaces/terminal/review_cli.py`**（220 行）
  - 公开符号：`register_review_parser()` (L61), `handle_review()` (L193)
- **`src/ergora/interfaces/terminal/routing_cli.py`**（56 行）
  - 公开符号：`add_filter()` (L10), `add_binding_options()` (L16), `role_matrix()` (L22), `bind_roles()` (L30)

## `interfaces/tui`（7 个文件，2,037 行）

- **`src/ergora/interfaces/tui/__init__.py`**（0 行）
- **`src/ergora/interfaces/tui/_tui_input.py`**（148 行）
  - 公开符号：`class ParsedInput` (L49), `class CommandResult` (L61), `parse_goal_objective()` (L70), `parse_input_line()` (L78), `truncate_output()` (L107), `handle_shell()` (L134)
- **`src/ergora/interfaces/tui/_tui_progress.py`**（250 行）
  - 公开符号：`snapshot_from_run_and_events()` (L96), `active_supervisor_run()` (L131), `class AutopilotPollCursor` (L141), `fetch_live_autopilot_update()` (L155), `build_autopilot_progress_snapshot()` (L179), `format_autopilot_hud_badge()` (L189)，…（另 1 项）
- **`src/ergora/interfaces/tui/_tui_session.py`**（637 行）
  - 公开符号：`class TuiSession` (L48)
- **`src/ergora/interfaces/tui/_tui_state.py`**（342 行）
  - 公开符号：`class TuiLaunchConfig` (L20), `class LocalGoalContract` (L46), `class LocalGoalState` (L94), `class GoalLockManager` (L130)
- **`src/ergora/interfaces/tui/tui.py`**（370 行）
  - 公开符号：`run_tui()` (L345)
- **`src/ergora/interfaces/tui/ui_cli.py`**（290 行）
  - 公开符号：`register_doctor_parser()` (L86), `register_ui_parsers()` (L92), `handle_tui()` (L120), `launch_default_tui()` (L142), `handle_doctor()` (L148), `handle_status()` (L175)，…（另 3 项）

## `issues`（7 个文件，1,766 行）

- **`src/ergora/issues/__init__.py`**（0 行）
- **`src/ergora/issues/application.py`**（356 行）
  - 公开符号：`show()` (L55), `remote_candidate()` (L59), `review_link()` (L141), `link_review()` (L152), `capture()` (L218), `snapshots()` (L256)，…（另 3 项）
- **`src/ergora/issues/backends.py`**（575 行）
  - 公开符号：`class IssueBackend` (L29), `class GitHubBackend` (L271), `class GitLabBackend` (L477), `for_binding()` (L570)
- **`src/ergora/issues/identity.py`**（109 行）
  - 公开符号：`tracker_identity()` (L18), `validate_snapshot()` (L65), `bind_snapshot()` (L101)
- **`src/ergora/issues/remote_readonly.py`**（207 行）
  - 公开符号：`build_readonly_binding()` (L72), `class GitHubReadOnlyTool` (L102)
- **`src/ergora/issues/snapshots.py`**（71 行）
  - 公开符号：`class ExportCandidate` (L15), `exported_source_candidate()` (L28), `validate_digest()` (L50), `snapshot_from_row()` (L55), `snapshot()` (L64)
- **`src/ergora/issues/writebacks.py`**（448 行）
  - 公开符号：`prepare()` (L260), `prepare_label()` (L264), `status()` (L328), `send()` (L346), `observe()` (L402), `validate_storage()` (L434)

## `operations`（6 个文件，2,399 行）

- **`src/ergora/operations/__init__.py`**（0 行）
- **`src/ergora/operations/backups.py`**（842 行）
  - 公开符号：`info()` (L421), `recovery_scope()` (L523), `verify()` (L714), `create()` (L740), `restore()` (L810)
- **`src/ergora/operations/evidence.py`**（293 行）
  - 公开符号：`aggregate_evidence()` (L277)
- **`src/ergora/operations/experience.py`**（587 行）
  - 公开符号：`class Inventory` (L34), `list_runs()` (L57), `cluster_failures()` (L178), `dismiss_advisory()` (L197), `advisory_hint()` (L213), `class Selection` (L235)，…（另 10 项）
- **`src/ergora/operations/services.py`**（377 行）
  - 公开符号：`status()` (L94), `local_temporal_recovery()` (L102), `control()` (L182), `logs()` (L321)
- **`src/ergora/operations/tools.py`**（300 行）
  - 公开符号：`installation_profiles()` (L28), `describe()` (L32), `catalog()` (L46), `class PublicResearchError` (L121), `public_research_addresses()` (L125), `doctor()` (L259)

## `review`（15 个文件，4,912 行）

- **`src/ergora/review/__init__.py`**（0 行）
- **`src/ergora/review/compaction_index.py`**（563 行）
  - 公开符号：`build_compaction_index()` (L545)
- **`src/ergora/review/compaction_signals.py`**（262 行）
  - 公开符号：`class NearClones` (L48), `scope()` (L110), `edits()` (L115), `class TestFakes` (L135), `fields()` (L162), `class ConfigFlags` (L208)
- **`src/ergora/review/dags.py`**（214 行）
  - 公开符号：`require_root_task()` (L9), `class ReviewDAG` (L25)
- **`src/ergora/review/findings.py`**（104 行）
  - 公开符号：`engineering()` (L15), `response_binding()` (L19), `valid_file()` (L23), `displayable()` (L35), `interpret()` (L45), `interpret_leaf()` (L79)，…（另 3 项）
- **`src/ergora/review/hotspot_tool.py`**（186 行）
  - 公开符号：`render()` (L37), `main()` (L46), `packet_selection()` (L70), `request_from_packet()` (L74), `prepare()` (L87), `run()` (L105)，…（另 2 项）
- **`src/ergora/review/hotspots.py`**（503 行）
  - 公开符号：`score_function_iterative()` (L151), `format_hotspots_json()` (L344), `analyze_review_packet()` (L472)
- **`src/ergora/review/hygiene.py`**（716 行）
  - 公开符号：`sanitize_path()` (L38), `normalize_newlines()` (L50), `parse_python()` (L155), `parse_error()` (L163), `class Signals` (L177), `bounded_tree()` (L188)，…（另 12 项）
- **`src/ergora/review/ledger.py`**（391 行）
  - 公开符号：`normalize_adjudications()` (L50), `parse_adjudication_cli_args()` (L60), `verify_report_ledger()` (L90), `validate_adjudications()` (L95), `location_fingerprint()` (L157), `latest()` (L193)，…（另 10 项）
- **`src/ergora/review/module_shape.py`**（414 行）
  - 公开符号：`wrapper()` (L35), `class Shape` (L122), `bound_names()` (L159), `class Bindings` (L243), `measure()` (L368), `parameter_bundles()` (L386)，…（另 1 项）
- **`src/ergora/review/packets.py`**（331 行）
  - 公开符号：`resolve_commits()` (L206), `encode()` (L221), `class Material` (L229), `check_material()` (L237), `prepare()` (L276), `read()` (L308)，…（另 1 项）
- **`src/ergora/review/partitions.py`**（361 行）
  - 公开符号：`class ReviewRange` (L30), `plan()` (L320), `plan_with_test_patches()` (L327)
- **`src/ergora/review/preflight.py`**（163 行）
  - 公开符号：`security_surface_touched()` (L23), `binding()` (L32), `summarize()` (L91), `verify()` (L102), `read()` (L113), `import_preflight()` (L133)
- **`src/ergora/review/sources.py`**（99 行）
  - 公开符号：`collect()` (L51), `read()` (L80)
- **`src/ergora/review/topology.py`**（605 行）
  - 公开符号：`sources()` (L28), `strongly_connected_components()` (L70), `module_name()` (L94), `runtime_nodes()` (L192), `class Import` (L197), `extract_imports()` (L222)，…（另 5 项）

## `runtime`（4 个文件，1,823 行）

- **`src/ergora/runtime/__init__.py`**（0 行）
- **`src/ergora/runtime/budget_clock.py`**（61 行）
  - 公开符号：`read_clock()` (L19), `authorize()` (L24), `validate()` (L35), `remaining()` (L52)
- **`src/ergora/runtime/fixed_checks.py`**（26 行）
  - 公开符号：`original_check_evidence()` (L11)
- **`src/ergora/runtime/landlock.py`**（1736 行）
  - 公开符号：`class LandlockProbe` (L288), `class LandlockPolicy` (L308), `probe_landlock()` (L395), `executable_readonly_roots()` (L478), `build_policy()` (L515), `validate_acceptance_launcher_runtime()` (L634)，…（另 10 项）

## `runtime/gpu`（7 个文件，3,317 行）

- **`src/ergora/runtime/gpu/__init__.py`**（0 行）
- **`src/ergora/runtime/gpu/_cluster_contract.py`**（183 行）
  - 公开符号：`utc_now()` (L20), `sha256_bytes()` (L24), `validate_timeout()` (L28), `default_run_command()` (L34), `run_safely()` (L43), `validate_identifier()` (L58)，…（另 5 项）
- **`src/ergora/runtime/gpu/_cluster_k8s.py`**（263 行）
  - 公开符号：`class KubernetesAllocator` (L123)
- **`src/ergora/runtime/gpu/_cluster_slurm.py`**（256 行）
  - 公开符号：`class SlurmAllocator` (L118)
- **`src/ergora/runtime/gpu/cluster_allocators.py`**（269 行）
  - 公开符号：`default_plugin_directory()` (L47), `discover_allocators()` (L238)
- **`src/ergora/runtime/gpu/gpu_guard.py`**（586 行）
  - 公开符号：`class GuardAdmissionRefused` (L37), `run_owned_guard()` (L195), `main()` (L575)
- **`src/ergora/runtime/gpu/gpu_pool.py`**（1760 行）
  - 公开符号：`class PoolUnavailable` (L52), `validate_configuration()` (L325), `validate_lease_selection()` (L341), `guard_source_sha256()` (L362), `runtime_source_sha256()` (L367), `inventory_observation()` (L376)，…（另 6 项）

## `runtime/jobs`（7 个文件，1,193 行）

- **`src/ergora/runtime/jobs/__init__.py`**（4 行）
- **`src/ergora/runtime/jobs/contract.py`**（172 行）
  - 公开符号：`validate_label()` (L16), `resource_name()` (L21), `class JobPreparationStopped` (L28), `class DeclaredOutput` (L36), `class JobSpec` (L61), `class JobHandle` (L138)，…（另 4 项）
- **`src/ergora/runtime/jobs/isolation.py`**（96 行）
  - 公开符号：`supports_blackbox_landlock()` (L52), `class IsolationPaths` (L57), `probe_blackbox_isolation()` (L63), `isolation_command()` (L70)
- **`src/ergora/runtime/jobs/k8s.py`**（351 行）
  - 公开符号：`render_manifest()` (L71), `verified_image_digest()` (L154), `class KubernetesJobRunner` (L204)
- **`src/ergora/runtime/jobs/local.py`**（308 行）
  - 公开符号：`class GpuLease` (L35), `class LocalJobRunner` (L129)
- **`src/ergora/runtime/jobs/local_worker.py`**（247 行）
  - 公开符号：`retry_windows_sharing()` (L20), `publish()` (L35), `class BlackboxCommandSpec` (L110), `blackbox_command()` (L176), `main()` (L205)
- **`src/ergora/runtime/jobs/registry.py`**（15 行）
  - 公开符号：`get_job_runner()` (L6)

## `runtime/process`（10 个文件，2,425 行）

- **`src/ergora/runtime/process/__init__.py`**（0 行）
- **`src/ergora/runtime/process/detached_spawn.py`**（145 行）
  - 公开符号：`spawn_linux_subreaper_detached()` (L88)
- **`src/ergora/runtime/process/process_identity.py`**（246 行）
  - 公开符号：`observe_process()` (L15), `identity()` (L24), `open_pidfd()` (L39), `send_signal_pidfd()` (L64), `signal_verified_leader_pidfd()` (L80), `notify_identity()` (L94)，…（另 1 项）
- **`src/ergora/runtime/process/process_streams.py`**（142 行）
- **`src/ergora/runtime/process/process_tree.py`**（124 行）
  - 公开符号：`prepare_supervised()` (L14), `reap_children()` (L107)
- **`src/ergora/runtime/process/processes.py`**（431 行）
  - 公开符号：`resolve_program()` (L25), `cancel_supervised()` (L36), `reset_supervised_cancel()` (L42), `run()` (L70)
- **`src/ergora/runtime/process/subreaper.py`**（468 行）
  - 公开符号：`pop_linux_subreaper_returncode()` (L23), `spawn_linux_subreaper_process()` (L144), `signal_linux_subreaper_stop()` (L391), `stop_linux_subreaper_process()` (L403)
- **`src/ergora/runtime/process/subreaper_child.py`**（493 行）
- **`src/ergora/runtime/process/windows_command.py`**（99 行）
- **`src/ergora/runtime/process/windows_job.py`**（277 行）
  - 公开符号：`class Job` (L38), `spawn_in_process_job()` (L219), `class SyncIoCanceller` (L247)

## `storage`（12 个文件，4,491 行）

- **`src/ergora/storage/__init__.py`**（0 行）
- **`src/ergora/storage/artifact_query.py`**（281 行）
  - 公开符号：`bounded_integer()` (L37), `select_query_target()` (L226)
- **`src/ergora/storage/artifacts.py`**（360 行）
  - 公开符号：`class EdgeIndexerSpec` (L36), `class ArtifactStore` (L52), `class VerifiedBlockFile` (L138), `handle_digest()` (L160), `validated_handles()` (L164), `class LocalReadOnlyArtifactStore` (L285)
- **`src/ergora/storage/assets.py`**（1141 行）
  - 公开符号：`class BundleCapacityError` (L30), `class WindowsReparsePointError` (L34), `check_document_tree()` (L38), `parse_json()` (L52), `observation_bytes()` (L75), `relative_path()` (L100)，…（另 28 项）
- **`src/ergora/storage/blobs.py`**（92 行）
  - 公开符号：`put_blob()` (L40), `get_blob()` (L72), `verify_blob()` (L82), `verify_blobs()` (L90)
- **`src/ergora/storage/candidate_exports.py`**（258 行）
  - 公开符号：`original_spec()` (L21), `class CandidateRecords` (L49), `creation()` (L153), `show()` (L164), `export_records()` (L183), `export_status()` (L217)，…（另 2 项）
- **`src/ergora/storage/cleanup.py`**（159 行）
  - 公开符号：`remove_tree_at()` (L127)
- **`src/ergora/storage/file_exchange.py`**（190 行）
  - 公开符号：`class ContractViolation` (L12), `require()` (L16), `identifier()` (L25), `safe_file()` (L30), `read_json()` (L50), `publish()` (L54)，…（另 1 项）
- **`src/ergora/storage/git.py`**（540 行）
  - 公开符号：`class GitLimits` (L39), `class GitOutput` (L47), `kill_session()` (L60), `drain_bounded()` (L68), `run_bounded()` (L119), `isolated_git_context()` (L217)，…（另 9 项）
- **`src/ergora/storage/git_repository.py`**（489 行）
  - 公开符号：`verify_ref_namespace_no_links()` (L316), `verify_worktree_git_dirs()` (L405)
- **`src/ergora/storage/state.py`**（634 行）
  - 公开符号：`owner_epoch()` (L77), `open_database()` (L86), `unsupported_schema_message()` (L111), `is_transient_sqlite_error()` (L194), `peek_header_ids()` (L242), `tracked_connection()` (L252)，…（另 7 项）
- **`src/ergora/storage/urls.py`**（347 行）
  - 公开符号：`is_loopback()` (L27), `class ParsedHttpUrl` (L39), `parse_http_url()` (L96), `is_public_unicast_ip()` (L142), `require_public_host()` (L158), `redact_proxy_url()` (L172)，…（另 8 项）
