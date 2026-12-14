# 自动生成代码地图

[English](../../architecture/CODE_MAP.md) · 简体中文 · [模块地图](module-map.md)

> **请勿手工编辑。** 本文件由 `scripts/dev/gen_code_map.py` 基于 `src/ergora/**/*.py` 的 Python AST 确定性生成，并受 `tests/test_repo_governance.py` 门禁校验。
> 新增辅助函数、解析器、CLI 子命令或子系统前，请先核对本图以确认是否已有现成实现。

- **追踪 Python 模块**：`246` 个文件（`99,971` 行）
- **子包列表**：`(root)`, `agents`, `autopilot`, `configuration`, `data`, `definitions`, `development`, `evidence`, `execution`, `graph`, `improvement`, `interfaces`, `issues`, `operations`, `runtime`, `storage`

## `(root)`（4 个文件，33 行）

- **`src/ergora/__init__.py`**（3 行）
- **`src/ergora/__main__.py`**（4 行）
- **`src/ergora/_paths.py`**（7 行）
- **`src/ergora/identity.py`**（19 行）
  - 公开符号：`canonical_json_bytes()` (L7), `canonical_sha256()` (L12), `sha256_bytes()` (L17)

## `agents`（33 个文件，21,047 行）

- **`src/ergora/agents/__init__.py`**（0 行）
- **`src/ergora/agents/a2a_client.py`**（419 行）
  - 公开符号：`class A2AError` (L43), `class A2ATransportError` (L47), `class A2ARPCError` (L51), `class A2ATimeoutError` (L61), `require_positive_finite()` (L65), `check_origin_url()` (L72)，…（另 7 项）
- **`src/ergora/agents/a2a_codex_peer.py`**（1032 行）
  - 公开符号：`class CodexPeerConfig` (L111), `build_agent_card()` (L176), `class CodexPeerRuntime` (L377), `class CodexA2AServer` (L794), `main()` (L981)
- **`src/ergora/agents/active_fixed_check.py`**（436 行）
  - 公开符号：`read_locator()` (L30), `command()` (L60), `run()` (L232), `receipt()` (L379)
- **`src/ergora/agents/artifact_query.py`**（81 行）
  - 公开符号：`class QueryOptions` (L18), `query_artifact()` (L42)
- **`src/ergora/agents/backend_adapters/__init__.py`**（0 行）
- **`src/ergora/agents/backend_adapters/antigravity.py`**（1723 行）
  - 公开符号：`cleanup_workspace_scratch_dir()` (L652), `class ReadonlyToolAudit` (L1087), `class AntigravityBackend` (L1146)
- **`src/ergora/agents/backend_adapters/base.py`**（350 行）
  - 公开符号：`class ProgressEvent` (L23), `class TokenUsage` (L31), `class ProviderMetrics` (L47), `class AdapterTelemetry` (L88), `token()` (L98), `complete_sum()` (L104)，…（另 6 项）
- **`src/ergora/agents/backend_adapters/claude.py`**（165 行）
  - 公开符号：`class ClaudeCodeBackend` (L41)
- **`src/ergora/agents/backend_adapters/codex.py`**（782 行）
  - 公开符号：`class CodexBackend` (L308)
- **`src/ergora/agents/backend_adapters/command.py`**（29 行）
  - 公开符号：`class CommandBackend` (L9)
- **`src/ergora/agents/backend_adapters/deepseek.py`**（481 行）
  - 公开符号：`class DeepSeekHarnessBackend` (L169), `class DeepSeekCliBackend` (L366)
- **`src/ergora/agents/backend_adapters/headless.py`**（55 行）
  - 公开符号：`read_events()` (L12), `headless_turn()` (L19), `check_headless_cwd()` (L39), `class HeadlessCliBackend` (L44)
- **`src/ergora/agents/backend_adapters/miniswe.py`**（57 行）
  - 公开符号：`class MiniSweBackend` (L14)
- **`src/ergora/agents/backend_adapters/quota.py`**（478 行）
  - 公开符号：`sanitize_excerpt()` (L167), `read_bounded_tail()` (L198), `read_bounded_file()` (L218), `iter_json_lines()` (L234), `match_quota_text()` (L289), `has_diagnostic_payload()` (L317)，…（另 2 项）
- **`src/ergora/agents/backends.py`**（88 行）
  - 公开符号：`supported_modes()` (L21), `enrich_model_catalog()` (L30), `supports_mode()` (L36), `scoped_mode()` (L41), `for_binding()` (L64), `attach_inference_routing()` (L75)
- **`src/ergora/agents/candidate_checks.py`**（257 行）
  - 公开符号：`main()` (L251)
- **`src/ergora/agents/check_operations.py`**（243 行）
  - 公开符号：`task_fixed_candidate_check()` (L23), `task_fixed_check_proof()` (L35), `register_action_observers()` (L147), `authorize_candidate_check()` (L177), `candidate_check_status()` (L195), `stop_candidate_check()` (L204)，…（另 3 项）
- **`src/ergora/agents/flow_map.py`**（78 行）
  - 公开符号：`class FlowMapBlocked` (L20), `flow_map_producers()` (L28), `validate_flow_map_payload()` (L57)
- **`src/ergora/agents/git_object_store.py`**（2111 行）
  - 公开符号：`line_break_count()` (L71), `class GitObjectProxyServer` (L1633)
- **`src/ergora/agents/graphs.py`**（2792 行）
  - 公开符号：`class PinnedFixedReview` (L50), `bounded_json()` (L110), `leaf_result_schema()` (L147), `class GraphLeafInputs` (L238), `class RoundOptions` (L1443), `select_graph_leaf_binding()` (L1489)，…（另 8 项）
- **`src/ergora/agents/invocation.py`**（1138 行）
  - 公开符号：`validate_stage_timing()` (L160), `write_stage_timing()` (L176), `build_pre_launch_stage_timing()` (L183), `binding_for()` (L893), `validate_binding()` (L899), `executable()` (L903)，…（另 3 项）
- **`src/ergora/agents/job_gpu.py`**（121 行）
  - 公开符号：`selected_pool()` (L14), `lease()` (L32), `class UnverifiedGpuRelease` (L64), `verify_release()` (L68)
- **`src/ergora/agents/job_readback.py`**（258 行）
  - 公开符号：`class CampaignReadback` (L36)
- **`src/ergora/agents/job_tool.py`**（720 行）
  - 公开符号：`is_blackbox()` (L45), `blackbox_identity()` (L49), `attempt_bytes()` (L56), `prepare()` (L88), `artifact_grant_paths()` (L182), `verify_blackbox_output()` (L199)，…（另 7 项）
- **`src/ergora/agents/mcp.py`**（3072 行）
  - 公开符号：`check_available()` (L171), `uninlined_skill_attachments()` (L191), `text_only_skill_attachment_remediation()` (L219), `text_only_skill_attachment_diagnostic()` (L260), `scope_resources()` (L287), `verify_repo_materialization()` (L414)，…（另 26 项）
- **`src/ergora/agents/packaging_consultation.py`**（110 行）
  - 公开符号：`binding()` (L14), `requester_task()` (L55), `request()` (L65), `task()` (L80), `reply()` (L86), `verify()` (L106)
- **`src/ergora/agents/recipient.py`**（256 行）
  - 公开符号：`class CodexRecipient` (L37)
- **`src/ergora/agents/recipient_gate.py`**（471 行）
  - 公开符号：`class RecipientBlocked` (L52), `require_supported_recipient()` (L56), `require_payload_support()` (L61), `verified_source()` (L66), `check_wake_commands()` (L97), `verified_receipt_recovery()` (L105)，…（另 9 项）
- **`src/ergora/agents/replay.py`**（86 行）
  - 公开符号：`run_case()` (L11)
- **`src/ergora/agents/review_requests.py`**（486 行）
  - 公开符号：`task_identity()` (L53), `prepare_graph_task()` (L90), `prepare()` (L125), `verify()` (L138), `prepare_finding()` (L235), `report()` (L388)，…（另 1 项）
- **`src/ergora/agents/runs.py`**（2552 行）
  - 公开符号：`attempt_artifact_paths()` (L68), `run_agent()` (L197), `check_restricted_permissions()` (L244), `preflight_graph_leaf()` (L378), `check_input()` (L392), `task_mcp_grant_digest()` (L425)，…（另 25 项）
- **`src/ergora/agents/workflow_tools.py`**（120 行）
  - 公开符号：`operation_identity()` (L17), `resolve()` (L46), `is_read_only_analyzer()` (L53), `catalog_nodes()` (L59), `admit_tools()` (L92)

## `autopilot`（72 个文件，30,680 行）

- **`src/ergora/autopilot/__init__.py`**（1 行）
- **`src/ergora/autopilot/_acceptance.py`**（303 行）
  - 公开符号：`build_acceptance_report()` (L246), `incumbent_fields()` (L299)
- **`src/ergora/autopilot/_admission.py`**（509 行）
  - 公开符号：`build_advisory_blocker_item()` (L27), `evaluate_evidence_trust()` (L140), `evaluate_run_evidence_trust()` (L175), `admission_report()` (L203), `frozen_review_requirement()` (L269), `require_unique_leaf_paths()` (L278)，…（另 9 项）
- **`src/ergora/autopilot/_agent_receipts.py`**（1029 行）
  - 公开符号：`class ReceiptVerificationError` (L46), `class VerifiedLeafReceipt` (L56), `response_text()` (L64), `classify_verdict_token()` (L70), `extract_dict_fields()` (L81), `extract_structured_fields()` (L104)，…（另 28 项）
- **`src/ergora/autopilot/_capacity.py`**（124 行）
  - 公开符号：`compute_leaf_prompt_budget()` (L13), `freeze_packet_diff_delivery_plan()` (L44), `compute_initial_prompt_budgets()` (L75), `prompt_headroom_diagnostics()` (L91), `check_initial_prompt_capacity()` (L110)
- **`src/ergora/autopilot/_checkpoints.py`**（301 行）
  - 公开符号：`resolve_checkpoint_target()` (L19), `resolve_checkpoint_map()` (L39), `gate_for_leaf()` (L57), `external_action()` (L64), `action_digest()` (L72), `require_action_approval()` (L76)，…（另 11 项）
- **`src/ergora/autopilot/_completion.py`**（349 行）
  - 公开符号：`verify_completed_workspace_leaf()` (L17), `load_admitted_acceptance_command()` (L105), `verify_completed_acceptance_command()` (L157), `verify_report_reviewer_verdicts()` (L209), `is_readonly_reviewless_auto_eligible()` (L257), `class Approval` (L274)，…（另 4 项）
- **`src/ergora/autopilot/_decisions.py`**（566 行）
  - 公开符号：`checkpoint_still_gates_pending()` (L29), `checkpoint_scope()` (L57), `release_pending_checkpoint_if_unblocked()` (L88), `apply_final_decision()` (L143), `apply_node_decision()` (L194), `apply_decision()` (L527)，…（另 1 项）
- **`src/ergora/autopilot/_dispatch.py`**（245 行）
  - 公开符号：`prepare_tickets_locked()` (L204)
- **`src/ergora/autopilot/_events.py`**（291 行）
  - 公开符号：`leaf_resource_meter()` (L61), `generation()` (L74), `insert()` (L80), `notify()` (L92), `append_event()` (L99), `append_leaf_completed_event()` (L126)，…（另 5 项）
- **`src/ergora/autopilot/_evidence.py`**（88 行）
  - 公开符号：`split_attachment()` (L18), `task_mcp_parts()` (L35), `publish()` (L49), `compact()` (L58), `expand()` (L67)
- **`src/ergora/autopilot/_feedback.py`**（317 行）
  - 公开符号：`extract_flow_map_identities()` (L44), `class FlowMapBlockError` (L65), `extract_advisory_blockers_for_leaf()` (L271)
- **`src/ergora/autopilot/_grants.py`**（221 行）
  - 公开符号：`spilled_context()` (L25), `spilled_evidence()` (L34), `external_context()` (L76), `register_spilled_upstream()` (L95), `verify_spilled_upstream_grants()` (L166), `verify_workspace_artifact_grants()` (L190)
- **`src/ergora/autopilot/_handoff_acceptance.py`**（216 行）
  - 公开符号：`handoff_approval()` (L128)
- **`src/ergora/autopilot/_handoff_evidence.py`**（335 行）
- **`src/ergora/autopilot/_handoff_files.py`**（227 行）
- **`src/ergora/autopilot/_handoff_payloads.py`**（209 行）
- **`src/ergora/autopilot/_handoff_receipts.py`**（299 行）
- **`src/ergora/autopilot/_invocation.py`**（469 行）
  - 公开符号：`execute_dispatch_unlocked()` (L422)
- **`src/ergora/autopilot/_outcomes.py`**（343 行）
  - 公开符号：`class LeafVerificationTarget` (L23), `outcome_from_custom_runner()` (L76), `transport_drop()` (L211), `native_transport_drop()` (L215), `inspect_verified_leaf_outcome()` (L315)
- **`src/ergora/autopilot/_owner_receipts.py`**（400 行）
  - 公开符号：`clock_domain()` (L31), `admission_clock()` (L75), `require_manual_final()` (L91), `admit()` (L96), `require_clock()` (L114), `history()` (L119)，…（另 6 项）
- **`src/ergora/autopilot/_patches.py`**（274 行）
  - 公开符号：`diff_index()` (L216), `check_workspace_capture_exclusions_for_receipt()` (L251)
- **`src/ergora/autopilot/_pauses.py`**（364 行）
  - 公开符号：`pause_at_leaf()` (L296)
- **`src/ergora/autopilot/_preverify.py`**（353 行）
  - 公开符号：`class PreverifyStaleError` (L22), `preverify_round_workspace_evidence()` (L254), `entry_capture_key()` (L319), `verify_entry_capture()` (L337)
- **`src/ergora/autopilot/_progression.py`**（342 行）
  - 公开符号：`begin_next_round()` (L76), `finalize_stopped()` (L115), `verify_benchmark_history()` (L164)
- **`src/ergora/autopilot/_projections.py`**（1778 行）
  - 公开符号：`feedback_note_visible_for_reviewer()` (L147), `render_advisory_blocker_lines()` (L159), `dispatch_notes()` (L173), `reviewer_feedback_guard()` (L182), `render_factual_tail_lines()` (L193), `render_factual_tail_bytes()` (L212)，…（另 31 项）
- **`src/ergora/autopilot/_provenance.py`**（519 行）
  - 公开符号：`read_admitted_leaf_bindings()` (L25), `declared_leaf_binding()` (L48), `verified_leaf_fallback_decision()` (L311), `build_leaf_provenance_entry()` (L339), `verify_report_review_provenance()` (L377), `validate_fallback_binding()` (L442)，…（另 2 项）
- **`src/ergora/autopilot/_receipts.py`**（27 行）
  - 公开符号：`verify_leaf()` (L9)
- **`src/ergora/autopilot/_records.py`**（103 行）
  - 公开符号：`class StaleEpochError` (L21), `retry_stale_epoch()` (L26), `check_stop()` (L38), `database()` (L53), `admission()` (L59), `projection()` (L66)，…（另 2 项）
- **`src/ergora/autopilot/_rollback.py`**（309 行）
- **`src/ergora/autopilot/_rounds.py`**（286 行）
  - 公开符号：`admission_coverage()` (L26), `class TrialSlots` (L37), `trial_slots()` (L43), `incumbent_at()` (L58), `stagnation_advisory()` (L107), `experiment_ledger()` (L126)，…（另 5 项）
- **`src/ergora/autopilot/_routing.py`**（240 行）
  - 公开符号：`verify_run_binding()` (L26), `class LeafAdmissionRejectionError` (L34), `class LeafTask` (L75), `routing_for_leaf()` (L159), `validate_codex_routing()` (L228)
- **`src/ergora/autopilot/_scheduler.py`**（2138 行）
  - 公开符号：`extract_leaves()` (L69), `verify_dispatch_leaves()` (L136), `observe_in_flight_for_stop()` (L249), `finalize_stopping_if_idle()` (L276), `refresh_tool_attempts()` (L646), `refresh_workspace_attempts()` (L654)，…（另 7 项）
- **`src/ergora/autopilot/_settlement.py`**（265 行）
  - 公开符号：`record_reconciliation()` (L30), `verify_settled_incumbent()` (L160), `finish_round_or_loop()` (L215)
- **`src/ergora/autopilot/_snapshots.py`**（624 行）
  - 公开符号：`class AdmissionSections` (L31), `snapshot_initial_context()` (L546)
- **`src/ergora/autopilot/_sources.py`**（459 行）
  - 公开符号：`read_repo_text()` (L138), `record_repo_view_ci_dirs()` (L387), `lesson_scope()` (L406), `admission_repo_scope()` (L412), `freeze_repo_view()` (L430)
- **`src/ergora/autopilot/_staging.py`**（192 行）
- **`src/ergora/autopilot/_store.py`**（344 行）
  - 公开符号：`remember_runner_outcome()` (L62), `live_runner_outcome()` (L70), `validate_run_id()` (L84), `runs_dir()` (L90), `run_dir()` (L95), `state_lock()` (L105)，…（另 15 项）
- **`src/ergora/autopilot/_task_context.py`**（490 行）
  - 公开符号：`verify_settled_workspace_captures_for_leaf()` (L197), `shared_task_prefix()` (L410)
- **`src/ergora/autopilot/_tasks.py`**（349 行）
  - 公开符号：`build_leaf_task()` (L123), `class OpeningAttempt` (L181), `verify_opening_rendering()` (L196), `verify_leaf_task_prefix()` (L232)
- **`src/ergora/autopilot/_tickets.py`**（569 行）
  - 公开符号：`leaf_cap_is_binding()` (L35), `compute_leaf_timeouts()` (L41), `remaining_wall_seconds()` (L58), `class TicketBinding` (L266), `bind_tickets()` (L271)
- **`src/ergora/autopilot/_types.py`**（254 行）
  - 公开符号：`class AutopilotConflictError` (L57), `class AutopilotNotFoundError` (L61), `class StartOptions` (L66), `class DecisionOptions` (L99), `class CheckpointOptions` (L119), `class ExecContext` (L129)，…（另 6 项）
- **`src/ergora/autopilot/_upstream.py`**（475 行）
  - 公开符号：`render_original_upstream()` (L67), `render_spilled_upstream()` (L111), `format_upstream_evidence()` (L426)
- **`src/ergora/autopilot/_views.py`**（378 行）
  - 公开符号：`verify_workspace_repo_ref()` (L98), `class WorkspaceViews` (L133), `is_candidate_reviewer()` (L216), `is_round_planner()` (L222), `class PlanningInputs` (L227), `planning_inputs()` (L236)，…（另 1 项）
- **`src/ergora/autopilot/benchmark.py`**（647 行）
  - 公开符号：`slots()` (L70), `validate_grant()` (L84), `read_round()` (L161), `seed_reference()` (L171), `paired_bootstrap()` (L186), `data_argument()` (L212)，…（另 9 项）
- **`src/ergora/autopilot/engine.py`**（1849 行）
  - 公开符号：`bind_start_options()` (L129), `start_run()` (L1141), `class DistillSynthesisOptions` (L1341), `distill_terminal_lessons()` (L1364), `advance_run()` (L1428), `retry_failed_run()` (L1441)，…（另 12 项）
- **`src/ergora/autopilot/experiment_cards.py`**（172 行）
  - 公开符号：`format_experiment_cards()` (L108), `validate_ceiling()` (L113), `parse_loop_feedback()` (L130), `parse_experiment_cards()` (L162)
- **`src/ergora/autopilot/external_ops.py`**（257 行）
  - 公开符号：`operation_for_attempt()` (L42), `class ExternalRequest` (L51), `begin_external_operation()` (L94), `job_handle()` (L123), `bind_external_handle()` (L141), `job_submit()` (L151)，…（另 2 项）
- **`src/ergora/autopilot/gpu_job_owner.py`**（55 行）
- **`src/ergora/autopilot/handoff.py`**（497 行）
  - 公开符号：`class EvidenceSubmission` (L37), `export_execution_handoff()` (L82), `inspect_handoff()` (L238), `list_handoffs()` (L261), `attach_execution_evidence()` (L298), `verify_evidence_packet()` (L389)，…（另 1 项）
- **`src/ergora/autopilot/observer_input.py`**（886 行）
  - 公开符号：`read()` (L223), `lesson_evidence()` (L840)
- **`src/ergora/autopilot/profiles.py`**（1236 行）
  - 公开符号：`ensure_safe_dir()` (L174), `validate_profile_name()` (L191), `validate_checkpoint_target()` (L200), `looks_like_credential_key()` (L211), `declared_budget()` (L310), `timeout_ceiling()` (L321)，…（另 22 项）
- **`src/ergora/autopilot/slice_metrics.py`**（197 行）
  - 公开符号：`development_policy()` (L37), `class SliceEndpoints` (L134), `change_metrics()` (L140), `current_metrics()` (L179), `budget_exceeded()` (L184), `status_advisory()` (L195)
- **`src/ergora/autopilot/supervisor.py`**（763 行）
  - 公开符号：`class OpenSessionOptions` (L61), `class TurnContext` (L72), `validate_session_id()` (L80), `load_session()` (L140), `list_sessions()` (L149), `open_session()` (L183)，…（另 4 项）
- **`src/ergora/autopilot/tool_nodes.py`**（559 行）
  - 公开符号：`class ToolEnded` (L36), `grant_clock()` (L49), `remaining_budget()` (L55), `submit_exploratory_probe()` (L68), `selection()` (L113), `request()` (L120)，…（另 11 项）
- **`src/ergora/autopilot/workspace/__init__.py`**（0 行）
- **`src/ergora/autopilot/workspace/acceptance.py`**（287 行）
- **`src/ergora/autopilot/workspace/capture.py`**（372 行）
  - 公开符号：`capture_round_evidence()` (L185), `render_workspace_receipt_lines()` (L313)
- **`src/ergora/autopilot/workspace/cleanup.py`**（200 行）
- **`src/ergora/autopilot/workspace/drops.py`**（464 行）
  - 公开符号：`create_round_evidence_dir()` (L47), `round_evidence_dir()` (L70)
- **`src/ergora/autopilot/workspace/evidence.py`**（231 行）
  - 公开符号：`evidence_handles()` (L106)
- **`src/ergora/autopilot/workspace/helper.py`**（469 行）
  - 公开符号：`class HelperLimits` (L99)
- **`src/ergora/autopilot/workspace/identity.py`**（333 行）
  - 公开符号：`class NoSurvivingWork` (L46), `class CaptureStoppedError` (L50), `class CaptureTimeoutError` (L54), `class CaptureRequest` (L59), `is_workspace_leaf()` (L78), `workspace_authorized()` (L94)，…（另 6 项）
- **`src/ergora/autopilot/workspace/manifest.py`**（213 行）
- **`src/ergora/autopilot/workspace/objects.py`**（293 行）
- **`src/ergora/autopilot/workspace/recovery.py`**（298 行）
  - 公开符号：`has_pending_acceptance_artifacts()` (L247), `reconcile_run_acceptance_artifacts()` (L258), `reconcile_stopped_writer()` (L277)
- **`src/ergora/autopilot/workspace/report.py`**（391 行）
  - 公开符号：`class DiffSections` (L60), `class GitSummary` (L293), `receipt_binding()` (L370)
- **`src/ergora/autopilot/workspace/repository.py`**（415 行）
- **`src/ergora/autopilot/workspace/rollback.py`**（594 行）
  - 公开符号：`class WorkspaceRollbackRequest` (L32), `class RollbackGitResult` (L47), `rollback_intent_path()` (L59), `has_pending_rollback_intent()` (L64), `clear_rollback_intent()` (L69), `verify_workspace_clean_for_admission()` (L277)，…（另 4 项）
- **`src/ergora/autopilot/workspace/sandbox.py`**（420 行）
  - 公开符号：`class AcceptanceLaunch` (L91), `probe_acceptance_host_sandbox()` (L226), `should_skip_candidate_git_for_acceptance()` (L233)
- **`src/ergora/autopilot/workspace/seal.py`**（430 行）
  - 公开符号：`class CaptureExpectations` (L330), `load_verified_round_capture()` (L351), `verify_saved_workspace_capture_matches()` (L408)
- **`src/ergora/autopilot/workspace/supervision.py`**（178 行）

## `configuration`（12 个文件，2,210 行）

- **`src/ergora/configuration/__init__.py`**（0 行）
- **`src/ergora/configuration/bindings.py`**（124 行）
  - 公开符号：`validate_agent_binding()` (L26), `validate_kernel_binding()` (L47), `validate_tracker_binding()` (L60), `development_snapshot()` (L88), `validate_binding()` (L103)
- **`src/ergora/configuration/catalog.py`**（294 行）
  - 公开符号：`resolve_binding()` (L30), `antigravity_model_effort_info()` (L90), `minimum_effort_model()` (L101), `validate_antigravity_model_effort()` (L113), `tool_effort_spec()` (L140), `switched_minimum_effort()` (L225)，…（另 2 项）
- **`src/ergora/configuration/document_yaml.py`**（72 行）
  - 公开符号：`load_document_yaml()` (L32)
- **`src/ergora/configuration/installation.py`**（10 行）
  - 公开符号：`validate_installation()` (L6)
- **`src/ergora/configuration/projects.py`**（186 行）
  - 公开符号：`new_document()` (L18), `create()` (L35), `list_projects()` (L45), `effective_configuration()` (L50), `native_authority_revision()` (L74), `bind()` (L90)，…（另 2 项）
- **`src/ergora/configuration/registration_files.py`**（73 行）
  - 公开符号：`registration_paths()` (L12), `registration_io()` (L18)
- **`src/ergora/configuration/registrations.py`**（542 行）
  - 公开符号：`publication_files()` (L118), `published_project()` (L150), `publication_identity()` (L198), `register()` (L387), `preview_import()` (L480), `apply_import()` (L485)，…（另 2 项）
- **`src/ergora/configuration/role_contracts.py`**（14 行）
  - 公开符号：`agent_contract()` (L10)
- **`src/ergora/configuration/routing.py`**（405 行）
  - 公开符号：`model_catalog()` (L79), `template_roles()` (L94), `apply_tool_effort()` (L104), `parse_tool_kv()` (L118), `parse_role_spec()` (L131), `role_matrix()` (L170)，…（另 5 项）
- **`src/ergora/configuration/validation.py`**（308 行）
  - 公开符号：`validate()` (L304)
- **`src/ergora/configuration/verification.py`**（182 行）
  - 公开符号：`sha()` (L23), `capacity()` (L27), `require_fields()` (L39), `require_digest()` (L44), `require_check_id()` (L49), `value_bytes()` (L54)，…（另 4 项）

## `data`（3 个文件，357 行）

- **`src/ergora/data/drivers/deepseek.py`**（224 行）
  - 公开符号：`call_directory()` (L18), `native_history_page()` (L36), `installed_versions()` (L135), `verify_mcp_tools()` (L142), `main()` (L162)
- **`src/ergora/data/drivers/forge.py`**（66 行）
  - 公开符号：`main()` (L17)
- **`src/ergora/data/drivers/mini.py`**（67 行）
  - 公开符号：`class ManagedLocalEnvironment` (L17), `main()` (L29)

## `definitions`（7 个文件，3,695 行）

- **`src/ergora/definitions/__init__.py`**（0 行）
- **`src/ergora/definitions/agents.py`**（89 行）
  - 公开符号：`result_schema()` (L12), `validate_result()` (L20), `validate_admission()` (L35), `inspect_bundle()` (L45), `library()` (L52), `import_bundle()` (L57)，…（另 6 项）
- **`src/ergora/definitions/bundles.py`**（601 行）
  - 公开符号：`read_json()` (L43), `convert_document()` (L50), `resource_changes_from_directory()` (L85), `check_path_spellings()` (L111), `inspect_bundle()` (L121), `shared_skill_sources()` (L176)，…（另 2 项）
- **`src/ergora/definitions/graph_contracts.py`**（86 行）
  - 公开符号：`class RouteBlocked` (L6), `fixed_check_review()` (L14), `candidate_check_reviewer()` (L49)
- **`src/ergora/definitions/packages.py`**（307 行）
  - 公开符号：`write_lock()` (L121), `write_preset_lock()` (L126), `sync()` (L276)
- **`src/ergora/definitions/skills.py`**（171 行）
  - 公开符号：`parse_leaf_selector()` (L24), `metadata()` (L37), `parse_metadata()` (L41), `versions()` (L56), `get()` (L69), `diff()` (L82)，…（另 4 项）
- **`src/ergora/definitions/workflows.py`**（2441 行）
  - 公开符号：`bundled_skill_ids()` (L190), `preset_bundle_sha256()` (L195), `preset_reference()` (L200), `inspect_preset_catalog()` (L307), `preset_leaf_projections_for_preset()` (L337), `preset_leaf_projections_for_root()` (L397)，…（另 49 项）

## `development`（11 个文件，2,257 行）

- **`src/ergora/development/__init__.py`**（0 行）
- **`src/ergora/development/dags.py`**（200 行）
  - 公开符号：`require_root_task()` (L9), `class ReviewDAG` (L25)
- **`src/ergora/development/review/__init__.py`**（0 行）
- **`src/ergora/development/review/findings.py`**（98 行）
  - 公开符号：`engineering()` (L15), `response_binding()` (L19), `valid_file()` (L23), `displayable()` (L35), `interpret()` (L45), `contract_fields()` (L79)，…（另 2 项）
- **`src/ergora/development/review/hotspot_tool.py`**（186 行）
  - 公开符号：`render()` (L37), `main()` (L46), `packet_selection()` (L70), `request_from_packet()` (L74), `prepare()` (L87), `run()` (L105)，…（另 2 项）
- **`src/ergora/development/review/hotspots.py`**（694 行）
  - 公开符号：`format_hotspots_json()` (L554), `analyze_review_packet()` (L630)
- **`src/ergora/development/review/ledger.py`**（192 行）
  - 公开符号：`location_fingerprint()` (L65), `latest()` (L74), `blocker_owners()` (L91), `settled()` (L96), `assigned()` (L108), `validate_followup()` (L129)，…（另 4 项）
- **`src/ergora/development/review/packets.py`**（245 行）
  - 公开符号：`resolve_commits()` (L144), `prepare()` (L159), `read()` (L225), `verify()` (L243)
- **`src/ergora/development/review/partitions.py`**（379 行）
  - 公开符号：`class ReviewRange` (L31), `plan()` (L340)
- **`src/ergora/development/review/preflight.py`**（163 行）
  - 公开符号：`security_surface_touched()` (L23), `binding()` (L32), `summarize()` (L91), `verify()` (L102), `read()` (L113), `import_preflight()` (L133)
- **`src/ergora/development/review/sources.py`**（100 行）
  - 公开符号：`collect()` (L50), `read()` (L81)

## `evidence`（5 个文件，1,940 行）

- **`src/ergora/evidence/__init__.py`**（0 行）
- **`src/ergora/evidence/agent_sources.py`**（239 行）
  - 公开符号：`class RunNotFound` (L26), `class ArtifactCapacityError` (L30), `class ArtifactIdentityError` (L34), `observation_failure()` (L38), `sync_descriptor()` (L52), `record()` (L60)，…（另 14 项）
- **`src/ergora/evidence/handoff.py`**（334 行）
  - 公开符号：`outcome_reference_state()` (L48), `create()` (L142), `verify()` (L283), `evidence()` (L288)
- **`src/ergora/evidence/mcp_cleanup.py`**（1263 行）
  - 公开符号：`check_scope_capacity()` (L46), `read_scope()` (L59), `launch_scope()` (L80), `launch_tools()` (L94), `parse_audit_events()` (L171), `verify_cleanup()` (L227)，…（另 11 项）
- **`src/ergora/evidence/original_jobs.py`**（104 行）
  - 公开符号：`main()` (L96)

## `execution`（8 个文件，1,751 行）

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
- **`src/ergora/execution/sandbox.py`**（192 行）
  - 公开符号：`container_identity()` (L16), `process_deadline()` (L33), `class Sandbox` (L54)
- **`src/ergora/execution/verification.py`**（377 行）
  - 公开符号：`validate_readback_source()` (L53), `validate_fixed_check_source()` (L69), `validate_fixed_check_locator()` (L86), `fixed_check_receipt_name()` (L99), `subject()` (L106), `script_input()` (L114)，…（另 8 项）

## `graph`（15 个文件，4,690 行）

- **`src/ergora/graph/__init__.py`**（0 行）
- **`src/ergora/graph/acceptance_contracts.py`**（192 行）
  - 公开符号：`safe_id()` (L42), `sha256()` (L46), `nonblank_text()` (L50), `git_oid()` (L54), `validate_human_approval_requirement()` (L58), `evidence_ref_id()` (L65)，…（另 9 项）
- **`src/ergora/graph/acceptance_projection.py`**（439 行）
  - 公开符号：`claim_record_name()` (L29), `claim_intent()` (L33), `validate_claim_command()` (L42), `claim_receipt()` (L95), `require_claim_receipt()` (L128), `verified_readback_resource_releases()` (L159)，…（另 1 项）
- **`src/ergora/graph/decision_receipts.py`**（376 行）
  - 公开符号：`validate_acceptance_contracts()` (L40), `fixed_check_publisher_actor()` (L118), `fixed_check_acceptance_decision()` (L122), `require_assignment_successor()` (L155), `acceptance_record_name()` (L171), `acceptance_intent()` (L175)，…（另 3 项）
- **`src/ergora/graph/durable_temporal.py`**（46 行）
  - 公开符号：`wait_for_next_round()` (L10)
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
- **`src/ergora/graph/receipts.py`**（399 行）
  - 公开符号：`operator()` (L58), `read_external_notice_payload()` (L94), `read_plan()` (L98), `class CampaignFiles` (L111)
- **`src/ergora/graph/signed_notice.py`**（12 行）
  - 公开符号：`authenticate()` (L8)
- **`src/ergora/graph/task_acceptance.py`**（461 行）
  - 公开符号：`evidence_ref_id()` (L25), `command_digest()` (L31), `validate_task_contract()` (L40), `evaluate_launch_fence()` (L51), `validate_decision_command()` (L218), `initial_projection()` (L243)，…（另 4 项）
- **`src/ergora/graph/temporal_history.py`**（978 行）
  - 公开符号：`memo()` (L71), `read_acceptance_history()` (L84), `class FollowupHistoryConflict` (L178), `class WakeHistoryConflict` (L186), `read_task_history()` (L195), `original()` (L884)，…（另 2 项）
- **`src/ergora/graph/wake_evidence.py`**（366 行）
  - 公开符号：`validate_recipient()` (L35), `require_recipient_binding()` (L44), `wake_intent()` (L55), `require_assignment_bindings()` (L61), `require_training_assignment_wait()` (L70), `assignment_intent()` (L84)，…（另 17 项）

## `improvement`（12 个文件，5,361 行）

- **`src/ergora/improvement/__init__.py`**（0 行）
- **`src/ergora/improvement/case_markdown.py`**（45 行）
  - 公开符号：`validate_id()` (L14), `split_front_matter()` (L21), `decode_markdown()` (L29)
- **`src/ergora/improvement/document_corrections.py`**（902 行）
  - 公开符号：`class NativePreparationConflict` (L51), `availability()` (L72), `read_preview()` (L142), `get_preview()` (L152), `inspect_proposal()` (L164), `prepare()` (L476)，…（另 10 项）
- **`src/ergora/improvement/evaluation.py`**（1002 行）
  - 公开符号：`manifest_sha256()` (L26), `case_input_sha256()` (L42), `split_overlap()` (L46), `register()` (L73), `suite()` (L115), `listing()` (L138)，…（另 14 项）
- **`src/ergora/improvement/kernel.py`**（278 行）
  - 公开符号：`validate_binding()` (L53), `available()` (L57), `listing()` (L80), `get()` (L86), `create()` (L172), `operate()` (L197)，…（另 4 项）
- **`src/ergora/improvement/lessons.py`**（317 行）
  - 公开符号：`allows_zero_token_failure()` (L48), `select_lesson_signal()` (L116), `distill_lessons()` (L228), `text_for_backend()` (L295), `recall_lessons()` (L304)
- **`src/ergora/improvement/memory.py`**（512 行）
  - 公开符号：`parse_expiry()` (L37), `catalog()` (L62), `records()` (L73), `observation_time()` (L78), `list_active_local()` (L134), `history()` (L140)，…（另 13 项）
- **`src/ergora/improvement/research.py`**（463 行）
  - 公开符号：`is_public_unicast_ip()` (L58), `pinned_opener()` (L111), `validate_url()` (L251), `validate_request()` (L255), `text_content()` (L279), `get()` (L288)，…（另 5 项）
- **`src/ergora/improvement/retrospectives.py`**（783 行）
  - 公开符号：`read_baseline_files()` (L124), `prepare()` (L166), `inspect_input()` (L213), `check()` (L279), `export()` (L295), `prepare_memory()` (L326)，…（另 8 项）
- **`src/ergora/improvement/rsi_policy.py`**（660 行）
  - 公开符号：`class RsiCadencePolicy` (L36), `check_milestone_rsi_admission()` (L62), `validate_disjoint_public_suite()` (L106), `class ObserverBudget` (L111), `observe()` (L332), `measure_template_trial()` (L443)，…（另 1 项）
- **`src/ergora/improvement/shared_cases.py`**（385 行）
  - 公开符号：`search()` (L254), `lesson_draft()` (L273), `applicable_lesson_cards()` (L290), `show()` (L303), `publication_lock()` (L336), `publish()` (L346)
- **`src/ergora/improvement/skill_adoption.py`**（14 行）
  - 公开符号：`adopt()` (L8)

## `interfaces`（21 个文件，9,790 行）

- **`src/ergora/interfaces/__init__.py`**（0 行）
- **`src/ergora/interfaces/animation_importer.py`**（869 行）
  - 公开符号：`class PackBuildOptions` (L272), `class GifImportOptions` (L285), `class PetInstallOptions` (L301), `curated_pet_catalog()` (L320), `sanitize_animation_id()` (L325), `parse_codex_pet_slug()` (L340)，…（另 9 项）
- **`src/ergora/interfaces/animations.py`**（887 行）
  - 公开符号：`is_windows_reserved_name()` (L61), `has_unsafe_control_chars()` (L67), `has_unsafe_ansi_escapes()` (L72), `strip_ansi()` (L77), `validate_animation_pack()` (L663), `local_packs_dir()` (L674)，…（另 9 项）
- **`src/ergora/interfaces/autopilot_cli.py`**（1343 行）
  - 公开符号：`class AdmissionFormatLimits` (L28), `format_advisory_blocker_lines()` (L260), `format_admission_lines()` (L285), `group_review_findings()` (L387), `format_run_human()` (L582), `format_stream_event_line()` (L624)，…（另 2 项）
- **`src/ergora/interfaces/autopilot_http.py`**（288 行）
  - 公开符号：`class AutopilotPayload` (L17), `class SaveProfilePayload` (L21), `class StartRunPayload` (L29), `class AdvanceRunPayload` (L49), `class DecideRunPayload` (L53), `class CheckpointPayload` (L66)，…（另 3 项）
- **`src/ergora/interfaces/brand.py`**（84 行）
  - 公开符号：`favicon_svg()` (L53), `animated_brand_svg()` (L58), `brand_payload()` (L63)
- **`src/ergora/interfaces/cli.py`**（1818 行）
  - 公开符号：`parser()` (L845), `main()` (L1808)
- **`src/ergora/interfaces/cluster_cli.py`**（158 行）
  - 公开符号：`register_cluster_parser()` (L23), `register_remote_github_parser()` (L62), `handle_cluster()` (L95), `handle_remote_github()` (L136)
- **`src/ergora/interfaces/command_completion.py`**（535 行）
  - 公开符号：`class CommandExpansion` (L30), `class CommandResolution` (L39), `class CompletionDiagnostic` (L47), `class CommandCompletionError` (L72), `resolve_command_token()` (L177), `resolve_command_argv()` (L492)
- **`src/ergora/interfaces/composition_preview.py`**（138 行）
  - 公开符号：`preview()` (L95)
- **`src/ergora/interfaces/definitions_http.py`**（138 行）
  - 公开符号：`class DefinitionImportPayload` (L16), `class DefinitionRevisionPayload` (L20), `class WorkflowRevisionCheckPayload` (L27), `class DefinitionFilePayload` (L31), `class DefinitionDocumentPayload` (L38), `class CompositionSelectionPayload` (L43)，…（另 3 项）
- **`src/ergora/interfaces/http_models.py`**（11 行）
  - 公开符号：`class Payload` (L6), `class RevisionPayload` (L10)
- **`src/ergora/interfaces/improvement_http.py`**（307 行）
  - 公开符号：`class HandoffEvidencePayload` (L21), `class RetrospectivePreparePayload` (L27), `class SkillRetrospectivePreparePayload` (L41), `class MemoryRetrospectivePreparePayload` (L47), `class WorkflowRetrospectivePreparePayload` (L52), `class RetrospectiveInputPayload` (L63)，…（另 13 项）
- **`src/ergora/interfaces/keybindings.py`**（217 行）
  - 公开符号：`keybindings_path()` (L117), `validate_overrides()` (L122), `load_keybindings()` (L161), `save_keybindings()` (L176), `reset_keybindings()` (L191), `keybindings_payload()` (L202)，…（另 1 项）
- **`src/ergora/interfaces/review_cli.py`**（165 行）
  - 公开符号：`register_review_parser()` (L59), `handle_review()` (L135)
- **`src/ergora/interfaces/routing_http.py`**（70 行）
  - 公开符号：`class RoleBindingsPreviewPayload` (L16), `class RoleBindingsApplyPayload` (L24), `enriched_model_catalog()` (L30), `build_routing_router()` (L37)
- **`src/ergora/interfaces/sessions_http.py`**（129 行）
  - 公开符号：`class CompositionInputPayload` (L16), `class CompositionRunPayload` (L33), `class AgentPayload` (L38), `class AgentContinuePayload` (L50), `class AgentStopPayload` (L58), `class KernelPayload` (L63)，…（另 1 项）
- **`src/ergora/interfaces/tui.py`**（1705 行）
  - 公开符号：`class TuiLaunchConfig` (L105), `class ParsedInput` (L121), `class LocalGoalContract` (L133), `class LocalGoalState` (L181), `class CommandResult` (L207), `parse_input_line()` (L528)，…（另 2 项）
- **`src/ergora/interfaces/ui_cli.py`**（482 行）
  - 公开符号：`register_doctor_parser()` (L154), `register_ui_parsers()` (L160), `handle_tui()` (L189), `launch_default_tui()` (L212), `handle_doctor()` (L218), `handle_status()` (L248)，…（另 4 项）
- **`src/ergora/interfaces/ui_http.py`**（66 行）
  - 公开符号：`build_ui_router()` (L21)
- **`src/ergora/interfaces/web.py`**（380 行）
  - 公开符号：`class ProjectPayload` (L45), `class BindingPayload` (L50), `class CorrectionSuggestionsPayload` (L54), `class DoctorPayload` (L59), `class ServicesPayload` (L63), `class RegistrationPayload` (L71)，…（另 12 项）

## `issues`（8 个文件，1,758 行）

- **`src/ergora/issues/__init__.py`**（0 行）
- **`src/ergora/issues/application.py`**（356 行）
  - 公开符号：`show()` (L55), `remote_candidate()` (L59), `review_link()` (L141), `link_review()` (L152), `capture()` (L218), `snapshots()` (L256)，…（另 3 项）
- **`src/ergora/issues/backends.py`**（579 行）
  - 公开符号：`class IssueBackend` (L33), `class GitHubBackend` (L275), `class GitLabBackend` (L481), `for_binding()` (L574)
- **`src/ergora/issues/candidates.py`**（30 行）
  - 公开符号：`exported_source_candidate()` (L10)
- **`src/ergora/issues/identity.py`**（108 行）
  - 公开符号：`tracker_identity()` (L18), `validate_snapshot()` (L64), `bind_snapshot()` (L100)
- **`src/ergora/issues/remote_readonly.py`**（207 行）
  - 公开符号：`build_readonly_binding()` (L72), `class GitHubReadOnlyTool` (L102)
- **`src/ergora/issues/snapshots.py`**（30 行）
  - 公开符号：`validate_digest()` (L9), `snapshot_from_row()` (L14), `snapshot()` (L23)
- **`src/ergora/issues/writebacks.py`**（448 行）
  - 公开符号：`prepare()` (L260), `prepare_label()` (L264), `status()` (L328), `send()` (L346), `observe()` (L402), `validate_storage()` (L434)

## `operations`（5 个文件，1,712 行）

- **`src/ergora/operations/__init__.py`**（0 行）
- **`src/ergora/operations/backups.py`**（842 行）
  - 公开符号：`info()` (L421), `recovery_scope()` (L523), `verify()` (L714), `create()` (L740), `restore()` (L810)
- **`src/ergora/operations/evidence.py`**（280 行）
  - 公开符号：`aggregate_evidence()` (L264)
- **`src/ergora/operations/services.py`**（377 行）
  - 公开符号：`status()` (L94), `local_temporal_recovery()` (L102), `control()` (L182), `logs()` (L321)
- **`src/ergora/operations/tools.py`**（213 行）
  - 公开符号：`installation_profiles()` (L27), `describe()` (L31), `catalog()` (L45), `doctor()` (L172)

## `runtime`（19 个文件，8,778 行）

- **`src/ergora/runtime/__init__.py`**（0 行）
- **`src/ergora/runtime/action_observations.py`**（54 行）
  - 公开符号：`class FixedCheckJobIdentityError` (L9), `class FixedCheckStatus` (L14), `require_identity()` (L27), `register_observer()` (L35), `observe()` (L40)
- **`src/ergora/runtime/budget_clock.py`**（61 行）
  - 公开符号：`read_clock()` (L19), `authorize()` (L24), `validate()` (L35), `remaining()` (L52)
- **`src/ergora/runtime/cluster_allocators.py`**（931 行）
  - 公开符号：`class JobReleaseObservation` (L140), `class QuotaSnapshot` (L180), `class ClusterAllocator` (L203), `class SlurmAllocator` (L325), `class KubernetesAllocator` (L557), `default_plugin_directory()` (L710)，…（另 1 项）
- **`src/ergora/runtime/commands.py`**（22 行）
  - 公开符号：`registered_command()` (L11)
- **`src/ergora/runtime/fixed_checks.py`**（26 行）
  - 公开符号：`original_check_evidence()` (L11)
- **`src/ergora/runtime/github_actions_notice.py`**（46 行）
  - 公开符号：`validate_source()` (L9), `verify_signature()` (L22), `verify_event()` (L34)
- **`src/ergora/runtime/gpu_guard.py`**（586 行）
  - 公开符号：`class GuardAdmissionRefused` (L37), `run_owned_guard()` (L195), `main()` (L575)
- **`src/ergora/runtime/gpu_pool.py`**（1759 行）
  - 公开符号：`class PoolUnavailable` (L52), `validate_configuration()` (L325), `validate_lease_selection()` (L341), `guard_source_sha256()` (L359), `runtime_source_sha256()` (L366), `inventory_observation()` (L375)，…（另 6 项）
- **`src/ergora/runtime/isolation.py`**（97 行）
  - 公开符号：`supports_blackbox_landlock()` (L52), `class IsolationPaths` (L57), `probe_blackbox_isolation()` (L63), `isolation_command()` (L70)
- **`src/ergora/runtime/jobs/__init__.py`**（4 行）
- **`src/ergora/runtime/jobs/contract.py`**（169 行）
  - 公开符号：`validate_label()` (L16), `resource_name()` (L21), `class JobPreparationStopped` (L28), `class DeclaredOutput` (L36), `class JobSpec` (L61), `class JobHandle` (L135)，…（另 4 项）
- **`src/ergora/runtime/jobs/k8s.py`**（347 行）
  - 公开符号：`render_manifest()` (L46), `verified_image_digest()` (L150), `class KubernetesJobRunner` (L200)
- **`src/ergora/runtime/jobs/local.py`**（307 行）
  - 公开符号：`class GpuLease` (L34), `class LocalJobRunner` (L128)
- **`src/ergora/runtime/jobs/local_worker.py`**（219 行）
  - 公开符号：`retry_windows_sharing()` (L18), `publish()` (L33), `blackbox_command()` (L107), `main()` (L177)
- **`src/ergora/runtime/jobs/registry.py`**（15 行）
  - 公开符号：`get_job_runner()` (L6)
- **`src/ergora/runtime/landlock.py`**（1736 行）
  - 公开符号：`class LandlockProbe` (L288), `class LandlockPolicy` (L308), `probe_landlock()` (L395), `executable_readonly_roots()` (L478), `build_policy()` (L515), `validate_acceptance_launcher_runtime()` (L634)，…（另 10 项）
- **`src/ergora/runtime/processes.py`**（2122 行）
  - 公开符号：`observe_process()` (L33), `identity()` (L42), `open_pidfd()` (L58), `send_signal_pidfd()` (L83), `signal_verified_leader_pidfd()` (L99), `pop_linux_subreaper_returncode()` (L128)，…（另 11 项）
- **`src/ergora/runtime/windows_job.py`**（277 行）
  - 公开符号：`class Job` (L38), `spawn_in_process_job()` (L219), `class SyncIoCanceller` (L247)

## `storage`（11 个文件，3,912 行）

- **`src/ergora/storage/__init__.py`**（0 行）
- **`src/ergora/storage/artifact_query.py`**（281 行）
  - 公开符号：`bounded_integer()` (L37), `select_query_target()` (L226)
- **`src/ergora/storage/artifacts.py`**（352 行）
  - 公开符号：`class EdgeIndexerSpec` (L29), `class ArtifactStore` (L45), `class VerifiedBlockFile` (L131), `handle_digest()` (L153), `validated_handles()` (L157), `class LocalReadOnlyArtifactStore` (L277)
- **`src/ergora/storage/assets.py`**（1146 行）
  - 公开符号：`class WindowsReparsePointError` (L25), `check_document_tree()` (L29), `parse_json()` (L43), `observation_bytes()` (L66), `relative_path()` (L91), `relative_input_path()` (L101)，…（另 25 项）
- **`src/ergora/storage/blobs.py`**（73 行）
  - 公开符号：`put_blob()` (L33), `get_blob()` (L63), `verify_blobs()` (L71)
- **`src/ergora/storage/candidate_exports.py`**（247 行）
  - 公开符号：`original_spec()` (L21), `class CandidateRecords` (L49), `creation()` (L153), `show()` (L164), `export_records()` (L183), `export_status()` (L217)，…（另 1 项）
- **`src/ergora/storage/file_exchange.py`**（190 行）
  - 公开符号：`class ContractViolation` (L12), `require()` (L16), `identifier()` (L25), `safe_file()` (L30), `read_json()` (L50), `publish()` (L54)，…（另 1 项）
- **`src/ergora/storage/git.py`**（550 行）
  - 公开符号：`class GitLimits` (L38), `class GitOutput` (L46), `kill_session()` (L59), `drain_bounded()` (L67), `run_bounded()` (L118), `isolated_git_context()` (L227)，…（另 8 项）
- **`src/ergora/storage/git_repository.py`**（489 行）
  - 公开符号：`verify_ref_namespace_no_links()` (L316), `verify_worktree_git_dirs()` (L405)
- **`src/ergora/storage/state.py`**（506 行）
  - 公开符号：`owner_epoch()` (L68), `open_database()` (L77), `unsupported_schema_message()` (L102), `peek_header_ids()` (L219), `tracked_connection()` (L229), `inspect_schema()` (L273)，…（另 4 项）
- **`src/ergora/storage/urls.py`**（78 行）
  - 公开符号：`class ParsedHttpUrl` (L14), `parse_http_url()` (L55)
