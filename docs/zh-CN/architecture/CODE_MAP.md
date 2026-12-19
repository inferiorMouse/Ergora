# 自动生成代码地图

[English](../../architecture/CODE_MAP.md) · 简体中文 · [模块地图](module-map.md)

> **请勿手工编辑。** 本文件由 `scripts/dev/gen_code_map.py` 基于 `src/ergora/**/*.py` 的 Python AST 确定性生成，并受 `tests/test_repo_governance.py` 门禁校验。
> 新增辅助函数、解析器、CLI 子命令或子系统前，请先核对本图以确认是否已有现成实现。

- **追踪 Python 模块**：`323` 个文件（`125,283` 行）
- **子包列表**：`(root)`, `agents`, `agents/attempts`, `agents/backend_adapters`, `agents/checks`, `agents/mcp`, `agents/repository`, `agents/sessions`, `agents/tools`, `agents/workflows`, `autopilot`, `autopilot/attempts`, `autopilot/coordination`, `autopilot/dispatch`, `autopilot/exports`, `autopilot/inputs`, `autopilot/policy`, `autopilot/prompts`, `autopilot/settlement`, `autopilot/state`, `autopilot/workspace/execution`, `autopilot/workspace/git`, `autopilot/workspace/receipts`, `configuration`, `data/drivers`, `definitions`, `evidence`, `execution`, `graph`, `improvement`, `interfaces`, `interfaces/http`, `interfaces/presentation`, `interfaces/terminal`, `interfaces/tui`, `issues`, `operations`, `review`, `runtime`, `runtime/gpu`, `runtime/jobs`, `runtime/process`, `storage`

## `(root)`（5 个文件，90 行）

- **`src/ergora/__init__.py`**（3 行）
- **`src/ergora/__main__.py`**（4 行）
- **`src/ergora/_paths.py`**（7 行）
- **`src/ergora/identity.py`**（34 行）
  - 公开符号：`canonical_json_bytes()` (L10), `canonical_sha256()` (L15), `sha256_bytes()` (L20), `sha256()` (L25), `nonblank_text()` (L29), `git_oid()` (L33)
- **`src/ergora/stdio.py`**（42 行）
  - 公开符号：`write_all()` (L8), `write_utf8()` (L22), `emit_utf8()` (L30), `emit_json()` (L39)

## `agents`（4 个文件，1,613 行）

- **`src/ergora/agents/candidate_checks.py`**（258 行）
  - 公开符号：`main()` (L252)
- **`src/ergora/agents/review_requests.py`**（505 行）
  - 公开符号：`task_identity()` (L53), `prepare_graph_task()` (L91), `prepare()` (L126), `verify()` (L139), `prepare_finding()` (L236), `report()` (L389)，…（另 1 项）
- **`src/ergora/agents/run_inspection.py`**（361 行）
  - 公开符号：`recent_run_count()` (L29), `runs()` (L36), `confirm_original_input()` (L42), `confirm_original_result()` (L57), `inspect_run()` (L215), `output()` (L306)
- **`src/ergora/agents/runs.py`**（489 行）
  - 公开符号：`run_agent()` (L39), `run_input()` (L185), `run_workspace()` (L271)

## `agents/attempts`（5 个文件，2,171 行）

- **`src/ergora/agents/attempts/invocation.py`**（1217 行）
  - 公开符号：`validate_stage_timing()` (L152), `write_stage_timing()` (L168), `build_pre_launch_stage_timing()` (L175), `binding_for()` (L933), `validate_binding()` (L939), `executable()` (L943)，…（另 5 项）
- **`src/ergora/agents/attempts/report_sources.py`**（101 行）
  - 公开符号：`assess()` (L61), `project_observation()` (L76)
- **`src/ergora/agents/attempts/run_admission.py`**（291 行）
  - 公开符号：`check_restricted_permissions()` (L87), `preflight_graph_leaf()` (L228), `check_input()` (L241)
- **`src/ergora/agents/attempts/run_delivery.py`**（405 行）
  - 公开符号：`task_mcp_grant_digest()` (L31), `verified_input_scope()` (L51), `verified_failed_reads()` (L165), `observed_read_coverage()` (L179), `external_delivery()` (L206), `verified_optional_uris()` (L219)，…（另 4 项）
- **`src/ergora/agents/attempts/run_records.py`**（157 行）
  - 公开符号：`attempt_artifact_paths()` (L34), `record_interrupted_attempt()` (L120)

## `agents/backend_adapters`（12 个文件，4,909 行）

- **`src/ergora/agents/backend_adapters/antigravity.py`**（1644 行）
  - 公开符号：`cleanup_workspace_scratch_dir()` (L657), `class ReadonlyToolAudit` (L1008), `class AntigravityBackend` (L1067)
- **`src/ergora/agents/backend_adapters/base.py`**（371 行）
  - 公开符号：`class MalformedResultJSON` (L24), `parse_result_json()` (L28), `class ProgressEvent` (L35), `class TokenUsage` (L46), `class ProviderMetrics` (L62), `class AdapterTelemetry` (L103)，…（另 8 项）
- **`src/ergora/agents/backend_adapters/claude.py`**（168 行）
  - 公开符号：`class ClaudeCodeBackend` (L42)
- **`src/ergora/agents/backend_adapters/codex.py`**（800 行）
  - 公开符号：`class CodexBackend` (L312)
- **`src/ergora/agents/backend_adapters/command.py`**（29 行）
  - 公开符号：`class CommandBackend` (L9)
- **`src/ergora/agents/backend_adapters/deepseek.py`**（486 行）
  - 公开符号：`class DeepSeekHarnessBackend` (L193), `class DeepSeekCliBackend` (L371)
- **`src/ergora/agents/backend_adapters/grant_walk.py`**（252 行）
  - 公开符号：`class Mount` (L22), `class Limits` (L30), `class Scan` (L84)
- **`src/ergora/agents/backend_adapters/headless.py`**（71 行）
  - 公开符号：`read_events()` (L14), `transcript_events()` (L21), `headless_turn()` (L35), `check_headless_cwd()` (L55), `class HeadlessCliBackend` (L60)
- **`src/ergora/agents/backend_adapters/miniswe.py`**（57 行）
  - 公开符号：`class MiniSweBackend` (L14)
- **`src/ergora/agents/backend_adapters/pi.py`**（452 行）
  - 公开符号：`class PiBackend` (L248)
- **`src/ergora/agents/backend_adapters/quota.py`**（478 行）
  - 公开符号：`sanitize_excerpt()` (L167), `read_bounded_tail()` (L198), `read_bounded_file()` (L218), `iter_json_lines()` (L234), `match_quota_text()` (L289), `has_diagnostic_payload()` (L317)，…（另 2 项）
- **`src/ergora/agents/backend_adapters/registry.py`**（101 行）
  - 公开符号：`supported_modes()` (L22), `enrich_model_catalog()` (L31), `supports_mode()` (L37), `scoped_mode()` (L42), `for_binding()` (L65), `effective_leaf_binding()` (L76)，…（另 1 项）

## `agents/checks`（3 个文件，754 行）

- **`src/ergora/agents/checks/action_observations.py`**（64 行）
  - 公开符号：`class FixedCheckJobIdentityError` (L10), `class FixedCheckStatus` (L15), `require_identity()` (L28), `register_observer()` (L36), `class ObservationControls` (L41), `observe()` (L47)
- **`src/ergora/agents/checks/active_fixed_check.py`**（437 行）
  - 公开符号：`read_locator()` (L30), `command()` (L60), `run()` (L233), `receipt()` (L380)
- **`src/ergora/agents/checks/check_operations.py`**（253 行）
  - 公开符号：`task_fixed_candidate_check()` (L37), `task_fixed_check_proof()` (L49), `register_action_observers()` (L159), `authorize_candidate_check()` (L187), `candidate_check_status()` (L205), `stop_candidate_check()` (L214)，…（另 3 项）

## `agents/mcp`（10 个文件，3,560 行）

- **`src/ergora/agents/mcp/artifact_query.py`**（81 行）
  - 公开符号：`class QueryOptions` (L18), `query_artifact()` (L42)
- **`src/ergora/agents/mcp/audit.py`**（553 行）
  - 公开符号：`read_audit()` (L19), `verify_native()` (L35), `same_receipt()` (L46), `verify_preflight()` (L54), `native_receipt()` (L69), `validated_read_range()` (L104)，…（另 6 项）
- **`src/ergora/agents/mcp/paging.py`**（357 行）
  - 公开符号：`class ReadOptions` (L17), `evidence_labels()` (L23), `merge_byte_spans()` (L33), `uncovered_spans()` (L57), `bounded_unread()` (L73)
- **`src/ergora/agents/mcp/resources.py`**（536 行）
  - 公开符号：`is_inlined_in_prompt()` (L29), `is_optional_reference()` (L35), `is_required_attachment()` (L54), `exhaustive_uris()` (L59), `packet_resource()` (L115), `repo_resource()` (L152)，…（另 9 项）
- **`src/ergora/agents/mcp/scope.py`**（267 行）
  - 公开符号：`check_available()` (L24), `uninlined_skill_attachments()` (L44), `text_only_skill_attachment_remediation()` (L74), `text_only_skill_attachment_diagnostic()` (L115), `scope_resources()` (L142), `scope_tools()` (L178)，…（另 3 项）
- **`src/ergora/agents/mcp/search.py`**（393 行）
  - 公开符号：`class GrepOptions` (L17), `class RepositorySearch` (L248)
- **`src/ergora/agents/mcp/search_host.py`**（100 行）
  - 公开符号：`request()` (L28), `host()` (L63)
- **`src/ergora/agents/mcp/server.py`**（536 行）
  - 公开符号：`launch()` (L30), `serve()` (L402), `probe()` (L481)
- **`src/ergora/agents/mcp/view.py`**（618 行）
  - 公开符号：`class ResourceView` (L36)
- **`src/ergora/agents/mcp/web_search.py`**（119 行）
  - 公开符号：`search()` (L76)

## `agents/repository`（5 个文件，2,123 行）

- **`src/ergora/agents/repository/git_blobs.py`**（314 行）
  - 公开符号：`line_break_count()` (L48)
- **`src/ergora/agents/repository/git_object_store.py`**（544 行）
- **`src/ergora/agents/repository/git_proxy.py`**（578 行）
  - 公开符号：`class GitObjectProxyServer` (L143)
- **`src/ergora/agents/repository/git_worker.py`**（299 行）
- **`src/ergora/agents/repository/repo_views.py`**（388 行）
  - 公开符号：`verify_repo_materialization()` (L121), `verified_git_index()` (L168), `repo_view_inventory_paths()` (L228), `class RepoViewOptions` (L238), `materialize_repo_view()` (L355)

## `agents/sessions`（7 个文件，2,149 行）

- **`src/ergora/agents/sessions/continuations.py`**（321 行）
  - 公开符号：`continuation_run_id()` (L18), `released_campaign_slot()` (L42), `continuation_receipt()` (L149), `campaign_recipient_receipt()` (L226), `campaign_preclaim_revoked()` (L297)
- **`src/ergora/agents/sessions/job_readback.py`**（276 行）
  - 公开符号：`class CampaignReadback` (L36)
- **`src/ergora/agents/sessions/recipient.py`**（256 行）
  - 公开符号：`class CodexRecipient` (L37)
- **`src/ergora/agents/sessions/recipient_gate.py`**（457 行）
  - 公开符号：`class RecipientBlocked` (L53), `require_supported_recipient()` (L57), `verified_source()` (L62), `check_wake_commands()` (L93), `verified_receipt_recovery()` (L101), `assignment_wait()` (L120)，…（另 7 项）
- **`src/ergora/agents/sessions/session_dispatch.py`**（382 行）
  - 公开符号：`continue_session()` (L124), `stop_session()` (L350)
- **`src/ergora/agents/sessions/session_records.py`**（255 行）
  - 公开符号：`class ObservationLimitError` (L24), `class SessionRejected` (L28), `sessions()` (L224), `inspect_session()` (L240)
- **`src/ergora/agents/sessions/session_worker.py`**（202 行）
  - 公开符号：`session_main()` (L24)

## `agents/tools`（4 个文件，991 行）

- **`src/ergora/agents/tools/_job_controls.py`**（55 行）
  - 公开符号：`local()` (L10), `failure()` (L36), `reopen()` (L49)
- **`src/ergora/agents/tools/job_gpu.py`**（123 行）
  - 公开符号：`selected_pool()` (L16), `lease()` (L34), `class UnverifiedGpuRelease` (L66), `verify_release()` (L70)
- **`src/ergora/agents/tools/job_tool.py`**（693 行）
  - 公开符号：`is_blackbox()` (L44), `blackbox_identity()` (L48), `attempt_bytes()` (L55), `prepare()` (L87), `artifact_grant_paths()` (L181), `verify_blackbox_output()` (L198)，…（另 7 项）
- **`src/ergora/agents/tools/workflow_tools.py`**（120 行）
  - 公开符号：`operation_identity()` (L17), `resolve()` (L46), `is_read_only_analyzer()` (L53), `catalog_nodes()` (L59), `admit_tools()` (L92)

## `agents/workflows`（12 个文件，3,257 行）

- **`src/ergora/agents/workflows/flow_map.py`**（78 行）
  - 公开符号：`class FlowMapBlocked` (L20), `flow_map_producers()` (L28), `validate_flow_map_payload()` (L57)
- **`src/ergora/agents/workflows/graph_bindings.py`**（383 行）
  - 公开符号：`class RoundOptions` (L63), `select_graph_leaf_binding()` (L115), `class BoundRoundOptions` (L336), `bind_round_options()` (L347)
- **`src/ergora/agents/workflows/graph_execution.py`**（511 行）
- **`src/ergora/agents/workflows/graph_followup.py`**（186 行）
- **`src/ergora/agents/workflows/graph_inputs.py`**（409 行）
  - 公开符号：`class PinnedFixedReview` (L35), `bounded_json()` (L85), `leaf_result_schema()` (L122), `class GraphLeafInputs` (L174)
- **`src/ergora/agents/workflows/graph_inspection.py`**（459 行）
  - 公开符号：`inspect_graph()` (L267)
- **`src/ergora/agents/workflows/graph_recovery.py`**（195 行）
- **`src/ergora/agents/workflows/graph_routes.py`**（176 行）
  - 公开符号：`route_decision()` (L21), `choose_agent()` (L31), `check_route_checkpoint()` (L43), `publish_route_record()` (L55), `accept_route_action()` (L76), `selects_follow_up()` (L100)，…（另 3 项）
- **`src/ergora/agents/workflows/graph_verification.py`**（227 行）
  - 公开符号：`check_fixed_read_cutoff()` (L79), `prepare_verification()` (L87), `read_verification()` (L105), `finish_verification()` (L126), `restore_fixed_read()` (L154), `recheck_fixed_read()` (L205)
- **`src/ergora/agents/workflows/graphs.py`**（382 行）
  - 公开符号：`run_graph()` (L67), `resume_graph()` (L176), `recover_leaf()` (L250), `recover()` (L289)
- **`src/ergora/agents/workflows/packaging_consultation.py`**（123 行）
  - 公开符号：`binding()` (L16), `requester_task()` (L57), `class PackagingHandoff` (L68), `request()` (L79), `task()` (L93), `reply()` (L99)，…（另 1 项）
- **`src/ergora/agents/workflows/replay.py`**（128 行）
  - 公开符号：`class ReplayBudget` (L20), `class ReplayRequest` (L28), `run_case()` (L33)

## `autopilot`（3 个文件，1,281 行）

- **`src/ergora/autopilot/__init__.py`**（1 行）
- **`src/ergora/autopilot/handoff.py`**（513 行）
  - 公开符号：`class EvidenceSubmission` (L38), `export_execution_handoff()` (L83), `inspect_handoff()` (L257), `list_handoffs()` (L273), `attach_execution_evidence()` (L313), `verify_evidence_packet()` (L405)，…（另 1 项）
- **`src/ergora/autopilot/supervisor.py`**（767 行）
  - 公开符号：`class OpenSessionOptions` (L68), `class TurnContext` (L79), `validate_session_id()` (L87), `load_session()` (L147), `list_sessions()` (L156), `open_session()` (L190)，…（另 4 项）

## `autopilot/attempts`（7 个文件，3,131 行）

- **`src/ergora/autopilot/attempts/_agent_receipts.py`**（799 行）
  - 公开符号：`class VerifiedLeafReceipt` (L64), `classify_verdict_token()` (L73), `extract_dict_fields()` (L84), `extract_structured_fields()` (L107), `matches_policy()` (L121), `retryable_response()` (L155)，…（另 15 项）
- **`src/ergora/autopilot/attempts/_completion.py`**（694 行）
  - 公开符号：`verify_completed_workspace_leaf()` (L37), `load_admitted_acceptance_command()` (L150), `acceptance_report_matches()` (L173), `acceptance_check_row()` (L180), `verified_check_row()` (L201), `requires_workspace_verification()` (L212)，…（另 21 项）
- **`src/ergora/autopilot/attempts/_outcomes.py`**（391 行）
  - 公开符号：`class LeafVerificationTarget` (L26), `apply_external_wait()` (L85), `outcome_from_custom_runner()` (L103), `transport_drop()` (L242), `native_transport_drop()` (L246), `inspect_verified_leaf_outcome()` (L355)
- **`src/ergora/autopilot/attempts/_receipts.py`**（349 行）
  - 公开符号：`verify_leaf()` (L19), `verify_replaced_review()` (L63), `verify_pending_response_retries()` (L136), `verify_journaled_attempts()` (L155), `has_review_retry()` (L219), `requires_review_journal()` (L228)，…（另 1 项）
- **`src/ergora/autopilot/attempts/_routing.py`**（261 行）
  - 公开符号：`verify_run_binding()` (L28), `class LeafAdmissionRejectionError` (L36), `class LeafTask` (L77), `routing_for_leaf()` (L171), `validate_codex_routing()` (L243)
- **`src/ergora/autopilot/attempts/gpu_job_owner.py`**（62 行）
- **`src/ergora/autopilot/attempts/tool_nodes.py`**（575 行）
  - 公开符号：`class ToolEnded` (L38), `grant_clock()` (L53), `remaining_budget()` (L59), `submit_exploratory_probe()` (L72), `selection()` (L118), `request()` (L125)，…（另 11 项）

## `autopilot/coordination`（7 个文件，6,524 行）

- **`src/ergora/autopilot/coordination/_council.py`**（222 行）
  - 公开符号：`recommendation()` (L37), `require_ordinary_feedback()` (L159), `prepare()` (L165), `admit_writer()` (L206)
- **`src/ergora/autopilot/coordination/_dossier.py`**（197 行）
  - 公开符号：`research_evidence()` (L22), `inspect()` (L125), `verify_import()` (L131), `read_opening()` (L142), `require_ordinary_inputs()` (L163), `import_evidence()` (L180)
- **`src/ergora/autopilot/coordination/_incident_projection.py`**（711 行）
  - 公开符号：`class IncidentProjection` (L38), `verify_cancelled()` (L134), `failure_observation()` (L147), `raw_events()` (L192), `interrupted_reads()` (L219), `project_indexed_skills()` (L257)，…（另 11 项）
- **`src/ergora/autopilot/coordination/_review_planning.py`**（129 行）
  - 公开符号：`verified_review_history()` (L40), `validate_candidate()` (L57), `class ReviewSelection` (L67), `select()` (L111)
- **`src/ergora/autopilot/coordination/_scheduler.py`**（2395 行）
  - 公开符号：`extract_leaves()` (L58), `verify_dispatch_leaves()` (L125), `observe_in_flight_for_stop()` (L244), `finalize_stopping_if_idle()` (L271), `refresh_tool_attempts()` (L726), `refresh_workspace_attempts()` (L734)，…（另 8 项）
- **`src/ergora/autopilot/coordination/engine.py`**（2026 行）
  - 公开符号：`bind_start_options()` (L134), `preview_start()` (L1126), `start_run()` (L1156), `class DistillSynthesisOptions` (L1354), `distill_terminal_lessons()` (L1377), `advance_run()` (L1448)，…（另 17 项）
- **`src/ergora/autopilot/coordination/observer_input.py`**（844 行）
  - 公开符号：`read()` (L150), `read_incident_projection()` (L160), `lesson_evidence()` (L800)

## `autopilot/dispatch`（3 个文件，1,547 行）

- **`src/ergora/autopilot/dispatch/_dispatch.py`**（239 行）
  - 公开符号：`prepare_tickets_locked()` (L192)
- **`src/ergora/autopilot/dispatch/_external_wait.py`**（665 行）
  - 公开符号：`cancelled_external_wait()` (L26), `suspend_live()` (L43), `suspend_on_recovery()` (L65), `suspend_entry_on_recovery()` (L97), `class PausedHeadMismatchError` (L109), `verify_paused_workspace_head()` (L113)，…（另 11 项）
- **`src/ergora/autopilot/dispatch/_invocation.py`**（643 行）
  - 公开符号：`store_measurement_receipt()` (L432), `execute_dispatch_unlocked()` (L595)

## `autopilot/exports`（5 个文件，1,323 行）

- **`src/ergora/autopilot/exports/_handoff_acceptance.py`**（210 行）
  - 公开符号：`handoff_approval()` (L123)
- **`src/ergora/autopilot/exports/_handoff_evidence.py`**（339 行）
- **`src/ergora/autopilot/exports/_handoff_files.py`**（228 行）
- **`src/ergora/autopilot/exports/_handoff_payloads.py`**（236 行）
- **`src/ergora/autopilot/exports/_handoff_receipts.py`**（310 行）

## `autopilot/inputs`（10 个文件，4,616 行）

- **`src/ergora/autopilot/inputs/_admission.py`**（695 行）
  - 公开符号：`build_advisory_blocker_item()` (L34), `evaluate_evidence_trust()` (L147), `evaluate_run_evidence_trust()` (L182), `admission_report()` (L210), `frozen_review_requirement()` (L276), `require_unique_leaf_paths()` (L285)，…（另 16 项）
- **`src/ergora/autopilot/inputs/_continuations.py`**（316 行）
  - 公开符号：`seal_wait()` (L24), `verify_wait_seal()` (L67), `disclosure_audience()` (L190), `prepare()` (L274), `read_grants()` (L288)
- **`src/ergora/autopilot/inputs/_grants.py`**（303 行）
  - 公开符号：`spilled_context()` (L31), `spilled_evidence()` (L40), `external_context()` (L82), `freeze_sibling()` (L113), `sibling_pointers()` (L132), `sibling_grants()` (L151)，…（另 3 项）
- **`src/ergora/autopilot/inputs/_patches.py`**（275 行）
  - 公开符号：`diff_index()` (L217), `check_workspace_capture_exclusions_for_receipt()` (L252)
- **`src/ergora/autopilot/inputs/_provenance.py`**（778 行）
  - 公开符号：`check_independent_families()` (L54), `writer_isolation()` (L88), `verify_writer_handoff()` (L102), `control_bindings()` (L119), `bind_context()` (L150), `read_admitted_leaf_bindings()` (L160)，…（另 12 项）
- **`src/ergora/autopilot/inputs/_receipt_inputs.py`**（490 行）
  - 公开符号：`class ReceiptVerificationError` (L29), `effective_leaf_mode()` (L38), `requires_mcp_receipt()` (L48), `extended_wall_grant()` (L114), `requires_leaf_envelope()` (L131), `mcp_identity()` (L144)，…（另 10 项）
- **`src/ergora/autopilot/inputs/_review_rotation.py`**（206 行）
  - 公开符号：`require_allowed_backend()` (L28), `rotate_review_models()` (L108), `achieved_rotation()` (L137), `review_route()` (L144), `review_ledger()` (L151), `carried_verdicts()` (L174)，…（另 2 项）
- **`src/ergora/autopilot/inputs/_snapshots.py`**（669 行）
  - 公开符号：`class AdmissionSections` (L36), `freeze_review_history()` (L375), `class FrozenInputs` (L467), `freeze_inputs()` (L607)
- **`src/ergora/autopilot/inputs/_sources.py`**（464 行）
  - 公开符号：`read_repo_text()` (L139), `record_repo_view_ci_dirs()` (L391), `lesson_scope()` (L410), `admission_repo_scope()` (L416), `freeze_repo_view()` (L435)
- **`src/ergora/autopilot/inputs/_views.py`**（420 行）
  - 公开符号：`verify_workspace_repo_ref()` (L101), `class WorkspaceViews` (L136), `is_candidate_reviewer()` (L205), `is_pre_writer_workspace_reader()` (L222), `is_round_planner()` (L231), `receives_trial_ledger()` (L235)，…（另 4 项）

## `autopilot/policy`（9 个文件，3,536 行）

- **`src/ergora/autopilot/policy/_control_flow.py`**（108 行）
  - 公开符号：`normalize_loop_rule()` (L12), `class InsufficientHeadroom` (L36), `check_headroom()` (L44), `route_schema()` (L52), `revision_target()` (L63), `node_revision_error()` (L67)，…（另 3 项）
- **`src/ergora/autopilot/policy/_isolation_hints.py`**（61 行）
  - 公开符号：`worker_warning()` (L30), `record()` (L42), `warn_degraded_isolation()` (L59)
- **`src/ergora/autopilot/policy/_types.py`**（311 行）
  - 公开符号：`class MeasurementProvider` (L62), `class AutopilotConflictError` (L80), `class AutopilotNotFoundError` (L84), `class StartOptions` (L89), `class DecisionOptions` (L135), `class CheckpointOptions` (L158)，…（另 7 项）
- **`src/ergora/autopilot/policy/benchmark.py`**（696 行）
  - 公开符号：`slots()` (L60), `run_slots()` (L64), `measurement_producers()` (L68), `upstream_paths()` (L78), `validate_grant()` (L86), `read_round()` (L163)，…（另 13 项）
- **`src/ergora/autopilot/policy/experiment_cards.py`**（172 行）
  - 公开符号：`format_experiment_cards()` (L108), `validate_ceiling()` (L113), `parse_loop_feedback()` (L130), `parse_experiment_cards()` (L162)
- **`src/ergora/autopilot/policy/paired.py`**（52 行）
  - 公开符号：`comparator_score()` (L32), `measured_workspace_gain()` (L37)
- **`src/ergora/autopilot/policy/profiles.py`**（1392 行）
  - 公开符号：`ensure_safe_dir()` (L181), `validate_profile_name()` (L198), `validate_checkpoint_target()` (L207), `looks_like_credential_key()` (L218), `declared_budget()` (L317), `timeout_ceiling()` (L328)，…（另 33 项）
- **`src/ergora/autopilot/policy/slice_metrics.py`**（298 行）
  - 公开符号：`development_policy()` (L45), `class SliceEndpoints` (L159), `preflight_advisory()` (L189), `change_metrics()` (L234), `current_metrics()` (L260), `budget_exceeded()` (L265)，…（另 2 项）
- **`src/ergora/autopilot/policy/trial_custody.py`**（446 行）
  - 公开符号：`validate_measurement_contract()` (L43), `frozen_contract()` (L72), `validate_measure_request()` (L79), `reserved_contract()` (L91), `validate_measurement_receipt()` (L146), `canonical_receipt_digest()` (L176)，…（另 14 项）

## `autopilot/prompts`（10 个文件，3,525 行）

- **`src/ergora/autopilot/prompts/_capacity.py`**（134 行）
  - 公开符号：`compute_leaf_prompt_budget()` (L17), `freeze_packet_diff_delivery_plan()` (L48), `compute_initial_prompt_budgets()` (L82), `prompt_headroom_diagnostics()` (L98), `check_initial_prompt_capacity()` (L117)
- **`src/ergora/autopilot/prompts/_feedback.py`**（318 行）
  - 公开符号：`extract_flow_map_identities()` (L45), `class FlowMapBlockError` (L66), `extract_advisory_blockers_for_leaf()` (L272)
- **`src/ergora/autopilot/prompts/_patch_history.py`**（93 行）
  - 公开符号：`patch_history_notice()` (L65)
- **`src/ergora/autopilot/prompts/_premise.py`**（85 行）
  - 公开符号：`freeze()` (L65), `verify()` (L80)
- **`src/ergora/autopilot/prompts/_project_skills.py`**（291 行）
  - 公开符号：`validate_targets()` (L21), `prepare_manifest()` (L270)
- **`src/ergora/autopilot/prompts/_staging.py`**（227 行）
- **`src/ergora/autopilot/prompts/_task_context.py`**（679 行）
  - 公开符号：`verify_settled_workspace_captures_for_leaf()` (L191), `diagnostic_evidence_refs()` (L344), `freeze_actor_context()` (L457), `shared_task_prefix()` (L597)
- **`src/ergora/autopilot/prompts/_tasks.py`**（572 行）
  - 公开符号：`freeze_host_workbench()` (L38), `build_leaf_task()` (L259), `class OpeningAttempt` (L345), `verify_opening_rendering()` (L360), `verify_leaf_task_prefix()` (L430)
- **`src/ergora/autopilot/prompts/_tickets.py`**（658 行）
  - 公开符号：`leaf_cap_is_binding()` (L35), `compute_leaf_timeouts()` (L41), `remaining_wall_seconds()` (L58), `class TicketBinding` (L277), `verify_auditor_checks()` (L282), `dispatch_pins()` (L291)，…（另 1 项）
- **`src/ergora/autopilot/prompts/_upstream.py`**（468 行）
  - 公开符号：`render_original_upstream()` (L60), `render_spilled_upstream()` (L104), `format_upstream_evidence()` (L419)

## `autopilot/settlement`（9 个文件，3,408 行）

- **`src/ergora/autopilot/settlement/_acceptance.py`**（525 行）
  - 公开符号：`summarize_review_outcome()` (L122), `format_review_outcome()` (L164), `retryable_review_gaps()` (L261), `build_acceptance_report()` (L432), `incumbent_fields()` (L509), `verified_revision()` (L516)
- **`src/ergora/autopilot/settlement/_challenges.py`**（131 行）
  - 公开符号：`hold()` (L75), `decide()` (L89)
- **`src/ergora/autopilot/settlement/_decisions.py`**（661 行）
  - 公开符号：`checkpoint_still_gates_pending()` (L22), `checkpoint_scope()` (L52), `release_pending_checkpoint_if_unblocked()` (L82), `apply_final_decision()` (L138), `apply_node_decision()` (L195), `apply_decision()` (L627)
- **`src/ergora/autopilot/settlement/_pauses.py`**（432 行）
  - 公开符号：`quality_facts()` (L176), `final_choices()` (L191), `pause_at_leaf()` (L324), `pause_for_headroom()` (L412), `pause_challenge()` (L419)
- **`src/ergora/autopilot/settlement/_preverify.py`**（399 行）
  - 公开符号：`class PreverifyStaleError` (L25), `prepare_counterfactual()` (L151), `round_state_key()` (L238), `preverify_round_workspace_evidence()` (L300), `entry_capture_key()` (L365), `verify_entry_capture()` (L383)
- **`src/ergora/autopilot/settlement/_progression.py`**（392 行）
  - 公开符号：`begin_next_round()` (L72), `finalize_stopped()` (L132), `verify_benchmark_history()` (L189)
- **`src/ergora/autopilot/settlement/_resolution_signals.py`**（137 行）
  - 公开符号：`response_eligible()` (L12), `extract_with_reason()` (L122)
- **`src/ergora/autopilot/settlement/_rollback.py`**（312 行）
- **`src/ergora/autopilot/settlement/_settlement.py`**（419 行）
  - 公开符号：`warn_external_submission()` (L32), `record_reconciliation()` (L45), `sprint_boundary()` (L204), `finish_round_or_loop()` (L284), `diagnostic_pending()` (L357), `diagnostic_exit()` (L368)，…（另 1 项）

## `autopilot/state`（12 个文件，6,153 行）

- **`src/ergora/autopilot/state/_checkpoints.py`**（461 行）
  - 公开符号：`decision_card()` (L25), `resolve_checkpoint_target()` (L33), `resolve_checkpoint_map()` (L53), `gate_for_leaf()` (L71), `pause_boundary()` (L78), `external_action()` (L95)，…（另 17 项）
- **`src/ergora/autopilot/state/_counterfactual.py`**（172 行）
  - 公开符号：`class CheckFailed` (L27), `scope()` (L31), `latest()` (L57), `has_seal()` (L87), `replay()` (L104), `arm_digests()` (L112)，…（另 2 项）
- **`src/ergora/autopilot/state/_events.py`**（392 行）
  - 公开符号：`leaf_resource_meter()` (L63), `generation()` (L76), `insert()` (L87), `notify()` (L99), `append_event()` (L106), `append_retry_event()` (L128)，…（另 7 项）
- **`src/ergora/autopilot/state/_evidence.py`**（82 行）
  - 公开符号：`split_attachment()` (L18), `task_mcp_parts()` (L35), `publish()` (L52), `expand()` (L61)
- **`src/ergora/autopilot/state/_measurement_history.py`**（281 行）
  - 公开符号：`shots()` (L17), `retain_attempt()` (L22), `retained_views()` (L35), `authenticate()` (L62), `index_entry()` (L71), `verify()` (L95)，…（另 3 项）
- **`src/ergora/autopilot/state/_measurements.py`**（335 行）
  - 公开符号：`reserve()` (L69), `active_contract()` (L112), `class MeasurementPending` (L150), `submit()` (L154), `stop()` (L208), `charge_recovery()` (L224)，…（另 3 项）
- **`src/ergora/autopilot/state/_owner_receipts.py`**（417 行）
  - 公开符号：`clock_domain()` (L32), `admission_clock()` (L76), `require_manual_final()` (L92), `admit()` (L97), `require_clock()` (L115), `history()` (L120)，…（另 6 项）
- **`src/ergora/autopilot/state/_projections.py`**（2008 行）
  - 公开符号：`feedback_note_visible_for_reviewer()` (L153), `render_advisory_blocker_lines()` (L165), `split_reviewer_feedback()` (L198), `reviewer_blockers()` (L254), `binding_note()` (L258), `dispatch_notes()` (L267)，…（另 44 项）
- **`src/ergora/autopilot/state/_records.py`**（136 行）
  - 公开符号：`class StaleEpochError` (L21), `retry_stale_epoch()` (L26), `check_stop()` (L38), `database()` (L53), `admission()` (L59), `projection()` (L67)，…（另 5 项）
- **`src/ergora/autopilot/state/_rounds.py`**（641 行）
  - 公开符号：`specialist_paths()` (L36), `triage_binding()` (L40), `triage_ready()` (L55), `has_triage_exclusion()` (L72), `report_leaves()` (L76), `admission_coverage()` (L90)，…（另 18 项）
- **`src/ergora/autopilot/state/_store.py`**（511 行）
  - 公开符号：`remember_runner_outcome()` (L80), `live_runner_outcome()` (L88), `validate_run_id()` (L102), `runs_dir()` (L108), `run_dir()` (L113), `state_lock()` (L123)，…（另 20 项）
- **`src/ergora/autopilot/state/external_ops.py`**（717 行）
  - 公开符号：`class ExternalWaitStoppedError` (L41), `operation_for_attempt()` (L60), `has_unresolved_submission()` (L69), `measurement_journal()` (L81), `class ExternalRequest` (L87), `begin_external_operation_tx()` (L101)，…（另 23 项）

## `autopilot/workspace/execution`（7 个文件，2,786 行）

- **`src/ergora/autopilot/workspace/execution/cleanup.py`**（48 行）
- **`src/ergora/autopilot/workspace/execution/drops.py`**（566 行）
  - 公开符号：`create_round_evidence_dir()` (L51), `round_evidence_dir()` (L74), `unresolved_submission()` (L80), `detect_drop_format()` (L122), `seal_evidence_drops()` (L137), `class CapturedDrop` (L234)
- **`src/ergora/autopilot/workspace/execution/helper.py`**（469 行）
  - 公开符号：`class HelperLimits` (L99)
- **`src/ergora/autopilot/workspace/execution/recovery.py`**（308 行）
  - 公开符号：`grader_cleanup_confirmed()` (L41), `has_pending_acceptance_artifacts()` (L257), `reconcile_run_acceptance_artifacts()` (L268), `reconcile_stopped_writer()` (L287)
- **`src/ergora/autopilot/workspace/execution/rollback.py`**（610 行）
  - 公开符号：`class WorkspaceRollbackRequest` (L32), `class RollbackGitResult` (L47), `rollback_intent_path()` (L59), `has_pending_rollback_intent()` (L64), `clear_rollback_intent()` (L69), `verify_workspace_clean_for_admission()` (L277)，…（另 5 项）
- **`src/ergora/autopilot/workspace/execution/sandbox.py`**（607 行）
  - 公开符号：`host_script_index()` (L97), `acceptance_profile()` (L101), `host_script_digest()` (L127), `class AcceptanceLaunch` (L164), `acceptance_controls()` (L374), `selected_abi()` (L382)，…（另 3 项）
- **`src/ergora/autopilot/workspace/execution/supervision.py`**（178 行）

## `autopilot/workspace/git`（4 个文件，1,245 行）

- **`src/ergora/autopilot/workspace/git/identity.py`**（318 行）
  - 公开符号：`class NoSurvivingWork` (L46), `class CaptureStoppedError` (L50), `class CaptureTimeoutError` (L54), `class CaptureRequest` (L59), `workspace_authorized()` (L78), `workspace_identity()` (L115)，…（另 6 项）
- **`src/ergora/autopilot/workspace/git/manifest.py`**（213 行）
- **`src/ergora/autopilot/workspace/git/objects.py`**（301 行）
- **`src/ergora/autopilot/workspace/git/repository.py`**（413 行）

## `autopilot/workspace/receipts`（6 个文件，2,355 行）

- **`src/ergora/autopilot/workspace/receipts/acceptance.py`**（517 行）
  - 公开符号：`seal_verifier_inputs()` (L36), `verify_measurement_evidence()` (L70), `producer_acceptance_passed()` (L124), `producer_acceptance_verdict()` (L130)
- **`src/ergora/autopilot/workspace/receipts/capture.py`**（363 行）
  - 公开符号：`capture_round_evidence()` (L247)
- **`src/ergora/autopilot/workspace/receipts/catalog.py`**（171 行）
  - 公开符号：`classify_provenance()` (L38), `submission_inventory_item()` (L58), `project_experiment_manifest()` (L119), `build_experiment_catalog()` (L124), `classify_evidence_completeness()` (L150)
- **`src/ergora/autopilot/workspace/receipts/evidence.py`**（334 行）
  - 公开符号：`class EvidenceFile` (L54), `evidence_handles()` (L127), `measurement_manifest()` (L168), `verify_host_summary()` (L203)
- **`src/ergora/autopilot/workspace/receipts/report.py`**（450 行）
  - 公开符号：`has_submissions()` (L46), `class DiffSections` (L69), `class GitSummary` (L322), `receipt_binding()` (L401), `workspace_summary()` (L425)
- **`src/ergora/autopilot/workspace/receipts/seal.py`**（520 行）
  - 公开符号：`class CaptureExpectations` (L375), `recover_and_load_round_capture()` (L403), `inspect_round_capture_readonly()` (L413), `load_verified_round_capture()` (L434), `verify_saved_workspace_capture_matches()` (L498)

## `configuration`（10 个文件，2,326 行）

- **`src/ergora/configuration/bindings.py`**（137 行）
  - 公开符号：`validate_agent_binding()` (L26), `validate_kernel_binding()` (L48), `validate_tracker_binding()` (L61), `development_snapshot()` (L88), `validate_binding()` (L114)
- **`src/ergora/configuration/catalog.py`**（320 行）
  - 公开符号：`resolve_binding()` (L30), `antigravity_model_effort_info()` (L94), `minimum_effort_model()` (L105), `validate_antigravity_model_effort()` (L117), `tool_effort_spec()` (L144), `binding_effort()` (L149)，…（另 4 项）
- **`src/ergora/configuration/document_yaml.py`**（72 行）
  - 公开符号：`load_document_yaml()` (L32)
- **`src/ergora/configuration/projects.py`**（214 行）
  - 公开符号：`project_output()` (L29), `new_document()` (L41), `create()` (L58), `list_projects()` (L68), `correction_suggestions_enabled()` (L73), `effective_configuration()` (L78)，…（另 4 项）
- **`src/ergora/configuration/registration_files.py`**（80 行）
  - 公开符号：`validate_installation()` (L12), `registration_paths()` (L19), `registration_io()` (L25)
- **`src/ergora/configuration/registrations.py`**（542 行）
  - 公开符号：`publication_files()` (L118), `published_project()` (L150), `publication_identity()` (L198), `register()` (L387), `preview_import()` (L480), `apply_import()` (L485)，…（另 2 项）
- **`src/ergora/configuration/role_contracts.py`**（14 行）
  - 公开符号：`agent_contract()` (L10)
- **`src/ergora/configuration/routing.py`**（444 行）
  - 公开符号：`model_family()` (L86), `model_catalog()` (L99), `template_roles()` (L114), `apply_tool_effort()` (L124), `parse_tool_kv()` (L138), `parse_role_spec()` (L151)，…（另 6 项）
- **`src/ergora/configuration/validation.py`**（308 行）
  - 公开符号：`validate()` (L304)
- **`src/ergora/configuration/verification.py`**（195 行）
  - 公开符号：`sha()` (L23), `capacity()` (L27), `require_fields()` (L39), `require_digest()` (L44), `require_check_id()` (L49), `value_bytes()` (L54)，…（另 4 项）

## `data/drivers`（3 个文件，360 行）

- **`src/ergora/data/drivers/deepseek.py`**（227 行）
  - 公开符号：`call_directory()` (L18), `native_history_page()` (L36), `installed_versions()` (L135), `verify_mcp_tools()` (L142), `main()` (L162)
- **`src/ergora/data/drivers/forge.py`**（66 行）
  - 公开符号：`main()` (L17)
- **`src/ergora/data/drivers/mini.py`**（67 行）
  - 公开符号：`class ManagedLocalEnvironment` (L17), `main()` (L29)

## `definitions`（8 个文件，4,876 行）

- **`src/ergora/definitions/agents.py`**（112 行）
  - 公开符号：`response_text()` (L16), `result_schema()` (L22), `validate_result()` (L30), `validate_admission()` (L45), `inspect_bundle()` (L55), `library()` (L62)，…（另 7 项）
- **`src/ergora/definitions/bundles.py`**（601 行）
  - 公开符号：`read_json()` (L43), `convert_document()` (L50), `resource_changes_from_directory()` (L85), `check_path_spellings()` (L111), `inspect_bundle()` (L121), `shared_skill_sources()` (L176)，…（另 2 项）
- **`src/ergora/definitions/evidence_report.py`**（351 行）
  - 公开符号：`class InvalidEvidenceReportError` (L23), `is_evidence_report_leaf()` (L42), `public_audience_from_task()` (L83), `public_audience_from_initial_context()` (L89), `check_envelope_audience()` (L98), `public_audience_from_input()` (L109)，…（另 4 项）
- **`src/ergora/definitions/graph_contracts.py`**（597 行）
  - 公开符号：`response_binding()` (L17), `preset_id()` (L21), `preset_version()` (L27), `preset_leaf_path()` (L33), `has_workspace_permission()` (L42), `has_context_resource()` (L49)，…（另 24 项）
- **`src/ergora/definitions/packages.py`**（316 行）
  - 公开符号：`dependency_closure()` (L75), `write_lock()` (L130), `write_preset_lock()` (L135), `sync()` (L285)
- **`src/ergora/definitions/skill_material.py`**（82 行）
  - 公开符号：`class SkillBindings` (L12), `validate_leaf_targets()` (L22), `rendered_bytes()` (L27), `uri()` (L31), `catalog_line()` (L35), `attachment_text()` (L40)，…（另 2 项）
- **`src/ergora/definitions/skills.py`**（355 行）
  - 公开符号：`project_selector()` (L25), `parse_leaf_selector()` (L29), `check_optional_references()` (L58), `validate_skill_metadata()` (L65), `metadata()` (L85), `parse_metadata()` (L114)，…（另 13 项）
- **`src/ergora/definitions/workflows.py`**（2462 行）
  - 公开符号：`bundled_skill_ids()` (L167), `preset_bundle_sha256()` (L172), `preset_reference()` (L177), `inspect_preset_catalog()` (L267), `preset_leaf_projections_for_preset()` (L321), `preset_leaf_projections_for_root()` (L381)，…（另 53 项）

## `evidence`（7 个文件，2,262 行）

- **`src/ergora/evidence/agent_sources.py`**（242 行）
  - 公开符号：`class RunNotFound` (L26), `class ArtifactCapacityError` (L30), `class ArtifactIdentityError` (L34), `observation_failure()` (L38), `sync_descriptor()` (L52), `record()` (L60)，…（另 14 项）
- **`src/ergora/evidence/experiments.py`**（227 行）
  - 公开符号：`experiment_location()` (L24), `roots()` (L33), `sealed_handle()` (L48), `check_audience()` (L58), `class Catalog` (L64), `load_catalog()` (L125)，…（另 3 项）
- **`src/ergora/evidence/git_commands.py`**（323 行）
  - 公开符号：`close_streams()` (L19), `kill_unreaped()` (L26), `wait_unreaped()` (L165), `run()` (L278)
- **`src/ergora/evidence/handoff.py`**（334 行）
  - 公开符号：`outcome_reference_state()` (L48), `create()` (L142), `verify()` (L283), `evidence()` (L288)
- **`src/ergora/evidence/mcp_cleanup.py`**（993 行）
  - 公开符号：`check_scope_capacity()` (L43), `read_scope()` (L56), `launch_scope()` (L77), `launch_tools()` (L92), `parse_audit_events()` (L171), `verify_cleanup()` (L227)，…（另 11 项）
- **`src/ergora/evidence/original_jobs.py`**（118 行）
  - 公开符号：`main()` (L110)
- **`src/ergora/evidence/workspace.py`**（25 行）
  - 公开符号：`capture_complete()` (L4), `evidence_exclusion()` (L17)

## `execution`（7 个文件，1,943 行）

- **`src/ergora/execution/capabilities.py`**（247 行）
  - 公开符号：`workspace_scratch()` (L70), `probe_host_workbench()` (L107), `render_host_workbench_lines()` (L142), `acceptance_capability()` (L195), `execution_capability_matrix()` (L211)
- **`src/ergora/execution/fixed_check_jobs.py`**（526 行）
  - 公开符号：`ledger()` (L43), `claim()` (L50), `class CandidateCheckJob` (L61), `require_budget_owner()` (L423), `load_job()` (L442), `pending_job()` (L447)，…（另 5 项）
- **`src/ergora/execution/fixed_checks.py`**（272 行）
  - 公开符号：`check_adapter()` (L25), `decode_check_request()` (L32), `operation_scope()` (L59), `check_context()` (L65), `check_workspace()` (L71), `read_record()` (L75)，…（另 8 项）
- **`src/ergora/execution/process_monitor.py`**（222 行）
  - 公开符号：`child_environment()` (L26), `mapped_command()` (L61), `snapshot()` (L66), `stop()` (L85), `run()` (L98)
- **`src/ergora/execution/registered.py`**（101 行）
  - 公开符号：`class Blocked` (L23), `require()` (L27), `read()` (L32), `write()` (L36), `slug()` (L46), `digest()` (L51)，…（另 4 项）
- **`src/ergora/execution/sandbox.py`**（194 行）
  - 公开符号：`container_identity()` (L17), `process_deadline()` (L34), `class Sandbox` (L62)
- **`src/ergora/execution/verification.py`**（381 行）
  - 公开符号：`validate_readback_source()` (L53), `validate_fixed_check_source()` (L69), `validate_fixed_check_locator()` (L86), `fixed_check_receipt_name()` (L99), `subject()` (L106), `script_input()` (L114)，…（另 9 项）

## `graph`（15 个文件，4,688 行）

- **`src/ergora/graph/acceptance_contracts.py`**（180 行）
  - 公开符号：`safe_id()` (L42), `validate_human_approval_requirement()` (L46), `evidence_ref_id()` (L53), `validate_evidence_ref()` (L59), `successor_dedup_key()` (L79), `require_same_successor()` (L90)，…（另 6 项）
- **`src/ergora/graph/acceptance_projection.py`**（439 行）
  - 公开符号：`claim_record_name()` (L29), `claim_intent()` (L33), `validate_claim_command()` (L42), `claim_receipt()` (L95), `require_claim_receipt()` (L128), `verified_readback_resource_releases()` (L159)，…（另 1 项）
- **`src/ergora/graph/decision_receipts.py`**（375 行）
  - 公开符号：`validate_acceptance_contracts()` (L39), `fixed_check_publisher_actor()` (L117), `fixed_check_acceptance_decision()` (L121), `require_assignment_successor()` (L154), `acceptance_record_name()` (L170), `acceptance_intent()` (L174)，…（另 3 项）
- **`src/ergora/graph/frozen_plan.py`**（415 行）
  - 公开符号：`validate_plan()` (L60), `validate_tasks()` (L112), `validate_assignment()` (L215), `rollover_intent()` (L247), `validate_rollover_command()` (L252), `require_rollover_receipt()` (L269)，…（另 9 项）
- **`src/ergora/graph/history.py`**（100 行）
  - 公开符号：`inspect()` (L14), `recheck_notice()` (L75)
- **`src/ergora/graph/kernel.py`**（545 行）
  - 公开符号：`concurrency()` (L12), `root_input_port()` (L22), `class WorkflowTool` (L34), `resource_meter()` (L61), `class RoundPlan` (L68), `class RoundControl` (L172)，…（另 11 项）
- **`src/ergora/graph/loop.py`**（59 行）
  - 公开符号：`class LoopNode` (L9)
- **`src/ergora/graph/receipt_fields.py`**（299 行）
  - 公开符号：`uuid_text()` (L81), `workflow_id()` (L88), `worker_queue()` (L92), `tasks_by_id()` (L97), `acceptance_contracts_by_id()` (L101), `training_readback_task()` (L105)，…（另 28 项）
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

## `improvement`（19 个文件，11,458 行）

- **`src/ergora/improvement/case_markdown.py`**（45 行）
  - 公开符号：`validate_id()` (L14), `split_front_matter()` (L21), `decode_markdown()` (L29)
- **`src/ergora/improvement/document_corrections.py`**（903 行）
  - 公开符号：`class NativePreparationConflict` (L52), `availability()` (L73), `read_preview()` (L143), `get_preview()` (L153), `inspect_proposal()` (L165), `prepare()` (L477)，…（另 10 项）
- **`src/ergora/improvement/eval_ledger.py`**（815 行）
  - 公开符号：`schedule()` (L205), `workload_sha256()` (L371), `class ReviewSelection` (L418), `verified_run()` (L451), `review_decision()` (L469), `observe()` (L557)，…（另 6 项）
- **`src/ergora/improvement/eval_metrics.py`**（140 行）
  - 公开符号：`binomial_intervals()` (L29), `summarize()` (L82)
- **`src/ergora/improvement/evaluation.py`**（1805 行）
  - 公开符号：`manifest_sha256()` (L40), `case_input_sha256()` (L56), `split_overlap()` (L60), `register()` (L87), `suite()` (L129), `listing()` (L152)，…（另 22 项）
- **`src/ergora/improvement/incident_clusters.py`**（521 行）
  - 公开符号：`bounded_lists()` (L35), `matches_outcome()` (L88), `evidence_reference()` (L125), `corroborated()` (L129), `failures()` (L137), `run_fence()` (L165)，…（另 12 项）
- **`src/ergora/improvement/kernel.py`**（278 行）
  - 公开符号：`validate_binding()` (L53), `available()` (L57), `listing()` (L80), `get()` (L86), `create()` (L172), `operate()` (L197)，…（另 4 项）
- **`src/ergora/improvement/lessons.py`**（448 行）
  - 公开符号：`allows_zero_token_failure()` (L54), `has_usable_metering()` (L72), `workspace_diagnostic_signals()` (L128), `select_lesson_signal()` (L197), `distill_lessons()` (L320), `neutral_premise_cards()` (L418)，…（另 3 项）
- **`src/ergora/improvement/memory.py`**（608 行）
  - 公开符号：`parse_expiry()` (L29), `catalog()` (L54), `records()` (L64), `observation_time()` (L69), `list_active_local()` (L121), `history()` (L127)，…（另 19 项）
- **`src/ergora/improvement/research.py`**（592 行）
  - 公开符号：`validate_request()` (L207), `text_content()` (L219), `get()` (L248), `listing()` (L257), `cancel()` (L264), `proposal()` (L271)，…（另 6 项）
- **`src/ergora/improvement/research_gate.py`**（284 行）
  - 公开符号：`source_url()` (L112), `validate_route()` (L122), `validate_observation()` (L136), `check_observation_host()` (L143), `validate_target()` (L150), `admit_research_request()` (L172)，…（另 2 项）
- **`src/ergora/improvement/retrospectives.py`**（1043 行）
  - 公开符号：`read_baseline_files()` (L125), `prepare()` (L167), `inspect_input()` (L214), `check()` (L280), `export()` (L296), `prepare_memory()` (L327)，…（另 14 项）
- **`src/ergora/improvement/rsi_artifacts.py`**（335 行）
  - 公开符号：`read_file()` (L21), `class FrozenReplay` (L134), `freeze()` (L142), `authenticate()` (L163), `require_confinement()` (L216), `replay_phase()` (L234)，…（另 1 项）
- **`src/ergora/improvement/rsi_custody.py`**（798 行）
  - 公开符号：`dismiss_advisory()` (L43), `is_advisory_dismissed()` (L65), `optimization_id()` (L74), `hypothesis_key()` (L86), `reserve_triage()` (L196), `reconcile_optimization()` (L326)，…（另 11 项）
- **`src/ergora/improvement/rsi_feedback.py`**（231 行）
  - 公开符号：`inventory()` (L27), `run_ids()` (L31), `check_fences()` (L126), `record()` (L134), `verified()` (L210), `incidents()` (L226)
- **`src/ergora/improvement/rsi_policy.py`**（782 行）
  - 公开符号：`class RsiCadencePolicy` (L38), `check_milestone_rsi_admission()` (L64), `validate_disjoint_public_suite()` (L108), `class ObserverBudget` (L113), `observe()` (L442), `measure_template_trial()` (L567)，…（另 1 项）
- **`src/ergora/improvement/shared_cases.py`**（531 行）
  - 公开符号：`search()` (L261), `default_library_path()` (L293), `normalize_diagnostic_signature()` (L300), `sibling_resource_uri()` (L345), `sibling_pointers()` (L378), `render_sibling_pointers()` (L398)，…（另 5 项）
- **`src/ergora/improvement/skill_adoption.py`**（19 行）
  - 公开符号：`adopt()` (L8)
- **`src/ergora/improvement/template_forge_eval.py`**（1280 行）
  - 公开符号：`workload_oracle_sha256()` (L37), `class Binding` (L43), `class StagedWorkflow` (L89), `class StagedArm` (L207), `target_objective()` (L269), `class CaseSpec` (L278)，…（另 15 项）

## `interfaces`（1 个文件，1,815 行）

- **`src/ergora/interfaces/cli.py`**（1815 行）
  - 公开符号：`parser()` (L911), `main()` (L1805)

## `interfaces/http`（7 个文件，1,483 行）

- **`src/ergora/interfaces/http/autopilot_http.py`**（324 行）
  - 公开符号：`class AutopilotPayload` (L23), `class SaveProfilePayload` (L27), `class StartRunPayload` (L35), `class AdvanceRunPayload` (L62), `class DecideRunPayload` (L66), `class CheckpointPayload` (L93)，…（另 3 项）
- **`src/ergora/interfaces/http/definitions_http.py`**（146 行）
  - 公开符号：`class DefinitionImportPayload` (L16), `class DefinitionRevisionPayload` (L20), `class WorkflowRevisionCheckPayload` (L27), `class DefinitionFilePayload` (L31), `class DefinitionDocumentPayload` (L38), `class CompositionSelectionPayload` (L43)，…（另 3 项）
- **`src/ergora/interfaces/http/http_models.py`**（11 行）
  - 公开符号：`class Payload` (L6), `class RevisionPayload` (L10)
- **`src/ergora/interfaces/http/improvement_http.py`**（359 行）
  - 公开符号：`class HandoffEvidencePayload` (L23), `class RetrospectivePreparePayload` (L29), `class SkillRetrospectivePreparePayload` (L43), `class MemoryRetrospectivePreparePayload` (L49), `class WorkflowRetrospectivePreparePayload` (L54), `class RetrospectiveInputPayload` (L65)，…（另 15 项）
- **`src/ergora/interfaces/http/routing_http.py`**（85 行）
  - 公开符号：`class RoleBindingsPreviewPayload` (L18), `class RoleBindingsApplyPayload` (L27), `enriched_model_catalog()` (L34), `build_routing_router()` (L41)
- **`src/ergora/interfaces/http/sessions_http.py`**（152 行）
  - 公开符号：`class CompositionInputPayload` (L20), `class CompositionRunPayload` (L38), `class AgentPayload` (L43), `class AgentContinuePayload` (L56), `class AgentStopPayload` (L64), `class KernelPayload` (L69)，…（另 1 项）
- **`src/ergora/interfaces/http/web.py`**（406 行）
  - 公开符号：`class ProjectPayload` (L52), `class BindingPayload` (L57), `class CorrectionSuggestionsPayload` (L61), `class DoctorPayload` (L66), `class ServicesPayload` (L70), `class RegistrationPayload` (L78)，…（另 12 项）

## `interfaces/presentation`（4 个文件，1,014 行）

- **`src/ergora/interfaces/presentation/brand.py`**（84 行）
  - 公开符号：`favicon_svg()` (L53), `animated_brand_svg()` (L58), `brand_payload()` (L63)
- **`src/ergora/interfaces/presentation/command_completion.py`**（565 行）
  - 公开符号：`class CommandExpansion` (L30), `class CommandResolution` (L39), `class CompletionDiagnostic` (L47), `class CommandCompletionError` (L72), `resolve_command_token()` (L177), `command_options()` (L492)，…（另 1 项）
- **`src/ergora/interfaces/presentation/composition_preview.py`**（148 行）
  - 公开符号：`preview()` (L119)
- **`src/ergora/interfaces/presentation/keybindings.py`**（217 行）
  - 公开符号：`keybindings_path()` (L117), `validate_overrides()` (L122), `load_keybindings()` (L161), `save_keybindings()` (L176), `reset_keybindings()` (L191), `keybindings_payload()` (L202)，…（另 1 项）

## `interfaces/terminal`（8 个文件，2,513 行）

- **`src/ergora/interfaces/terminal/autopilot_args.py`**（305 行）
  - 公开符号：`register_autopilot_parser()` (L247)
- **`src/ergora/interfaces/terminal/autopilot_cli.py`**（1248 行）
  - 公开符号：`class AdmissionFormatLimits` (L35), `format_advisory_blocker_lines()` (L259), `format_admission_lines()` (L284), `group_review_findings()` (L386), `format_run_human()` (L670), `format_stream_event_line()` (L723)，…（另 1 项）
- **`src/ergora/interfaces/terminal/cluster_cli.py`**（210 行）
  - 公开符号：`register_cluster_parser()` (L23), `register_github_parser()` (L62), `handle_cluster()` (L94), `handle_github()` (L135), `register_gpu_pool_parser()` (L160), `handle_gpu_pool()` (L186)
- **`src/ergora/interfaces/terminal/exp_cli.py`**（327 行）
  - 公开符号：`register_exp_parser()` (L38), `render_advisory()` (L219), `handle_exp()` (L291), `maybe_emit_advisory()` (L311)
- **`src/ergora/interfaces/terminal/leaf_cli.py`**（43 行）
  - 公开符号：`add_options()` (L10), `run_input()` (L36)
- **`src/ergora/interfaces/terminal/measurement_provider.py`**（66 行）
  - 公开符号：`load()` (L36)
- **`src/ergora/interfaces/terminal/review_cli.py`**（258 行）
  - 公开符号：`register_review_parser()` (L68), `handle_review()` (L214)
- **`src/ergora/interfaces/terminal/routing_cli.py`**（56 行）
  - 公开符号：`add_filter()` (L10), `add_binding_options()` (L16), `role_matrix()` (L22), `bind_roles()` (L30)

## `interfaces/tui`（6 个文件，2,018 行）

- **`src/ergora/interfaces/tui/_tui_input.py`**（148 行）
  - 公开符号：`class ParsedInput` (L49), `class CommandResult` (L61), `parse_goal_objective()` (L70), `parse_input_line()` (L78), `truncate_output()` (L107), `handle_shell()` (L134)
- **`src/ergora/interfaces/tui/_tui_progress.py`**（247 行）
  - 公开符号：`snapshot_from_run_and_events()` (L96), `active_supervisor_run()` (L132), `class AutopilotPollCursor` (L142), `fetch_live_autopilot_update()` (L156), `build_autopilot_progress_snapshot()` (L180), `format_autopilot_hud_badge()` (L190)，…（另 1 项）
- **`src/ergora/interfaces/tui/_tui_session.py`**（637 行）
  - 公开符号：`class TuiSession` (L48)
- **`src/ergora/interfaces/tui/_tui_state.py`**（342 行）
  - 公开符号：`class TuiLaunchConfig` (L20), `class LocalGoalContract` (L46), `class LocalGoalState` (L94), `class GoalLockManager` (L130)
- **`src/ergora/interfaces/tui/tui.py`**（370 行）
  - 公开符号：`run_tui()` (L345)
- **`src/ergora/interfaces/tui/ui_cli.py`**（274 行）
  - 公开符号：`register_doctor_parser()` (L78), `register_ui_parsers()` (L87), `handle_tui()` (L115), `launch_default_tui()` (L137), `handle_doctor()` (L143), `handle_resume()` (L192)，…（另 2 项）

## `issues`（6 个文件，1,764 行）

- **`src/ergora/issues/application.py`**（356 行）
  - 公开符号：`show()` (L62), `remote_candidate()` (L66), `review_link()` (L145), `link_review()` (L156), `capture()` (L220), `snapshots()` (L258)，…（另 3 项）
- **`src/ergora/issues/backends.py`**（575 行）
  - 公开符号：`class IssueBackend` (L29), `class GitHubBackend` (L271), `class GitLabBackend` (L477), `for_binding()` (L570)
- **`src/ergora/issues/identity.py`**（109 行）
  - 公开符号：`tracker_identity()` (L18), `validate_snapshot()` (L65), `bind_snapshot()` (L101)
- **`src/ergora/issues/remote_readonly.py`**（207 行）
  - 公开符号：`build_readonly_binding()` (L72), `class GitHubReadOnlyTool` (L102)
- **`src/ergora/issues/snapshots.py`**（70 行）
  - 公开符号：`class ExportCandidate` (L14), `exported_source_candidate()` (L27), `validate_digest()` (L49), `snapshot_from_row()` (L54), `snapshot()` (L63)
- **`src/ergora/issues/writebacks.py`**（447 行）
  - 公开符号：`prepare()` (L259), `prepare_label()` (L263), `status()` (L327), `send()` (L345), `observe()` (L401), `validate_storage()` (L433)

## `operations`（6 个文件，3,127 行）

- **`src/ergora/operations/backups.py`**（842 行）
  - 公开符号：`info()` (L421), `recovery_scope()` (L523), `verify()` (L714), `create()` (L740), `restore()` (L810)
- **`src/ergora/operations/evidence.py`**（293 行）
  - 公开符号：`aggregate_evidence()` (L277)
- **`src/ergora/operations/experience.py`**（882 行）
  - 公开符号：`class Inventory` (L36), `list_runs()` (L59), `cluster_failures()` (L181), `find_observed_cluster()` (L197), `dismiss_advisory()` (L215), `advisory_hint()` (L231)，…（另 17 项）
- **`src/ergora/operations/rsi_observability.py`**（431 行）
  - 公开符号：`bucketed_telemetry()` (L370), `trajectory_view()` (L390), `passive_affordance_audit()` (L397)
- **`src/ergora/operations/services.py`**（377 行）
  - 公开符号：`status()` (L94), `local_temporal_recovery()` (L102), `control()` (L182), `logs()` (L321)
- **`src/ergora/operations/tools.py`**（302 行）
  - 公开符号：`installation_profiles()` (L28), `describe()` (L32), `catalog()` (L46), `class PublicResearchError` (L121), `public_research_addresses()` (L125), `doctor()` (L261)

## `review`（18 个文件，7,023 行）

- **`src/ergora/review/compaction_index.py`**（578 行）
  - 公开符号：`build_compaction_index()` (L560)
- **`src/ergora/review/compaction_scan.py`**（361 行）
  - 公开符号：`package()` (L21), `clone_shape()` (L54), `clone()` (L62), `references()` (L71), `qualified_name()` (L147), `resolve_import()` (L152)，…（另 7 项）
- **`src/ergora/review/compaction_signals.py`**（390 行）
  - 公开符号：`class NearClones` (L57), `scope()` (L119), `edits()` (L124), `class TestFakes` (L151), `fields()` (L178), `import_bindings()` (L263)，…（另 2 项）
- **`src/ergora/review/dags.py`**（214 行）
  - 公开符号：`require_root_task()` (L9), `class ReviewDAG` (L25)
- **`src/ergora/review/findings.py`**（282 行）
  - 公开符号：`engineering()` (L16), `is_engineering_review_leaf()` (L20), `engineering_leaf()` (L24), `triaged()` (L29), `triage_locations()` (L33), `triage_rejected()` (L41)，…（另 12 项）
- **`src/ergora/review/hotspot_tool.py`**（187 行）
  - 公开符号：`render()` (L38), `main()` (L47), `packet_selection()` (L71), `request_from_packet()` (L75), `prepare()` (L88), `run()` (L106)，…（另 2 项）
- **`src/ergora/review/hotspots.py`**（511 行）
  - 公开符号：`score_function_iterative()` (L151), `format_hotspots_json()` (L344), `analyze_review_packet()` (L478)
- **`src/ergora/review/hygiene.py`**（689 行）
  - 公开符号：`sanitize_path()` (L40), `normalize_newlines()` (L52), `changed_after_lines()` (L144), `parse_python()` (L157), `parse_error()` (L165), `bounded_tree()` (L174)，…（另 17 项）
- **`src/ergora/review/hygiene_signals.py`**（553 行）
  - 公开符号：`class Previous` (L20), `class Signals` (L27), `dotted_name()` (L55), `test_signals()` (L532)
- **`src/ergora/review/ledger.py`**（574 行）
  - 公开符号：`adjudication_selectors()` (L81), `normalize_adjudications()` (L103), `parse_adjudication_cli_args()` (L113), `verify_report_ledger()` (L143), `validate_adjudications()` (L148), `with_default_axis()` (L170)，…（另 19 项）
- **`src/ergora/review/map_bundle.py`**（101 行）
  - 公开符号：`bundle_slices()` (L44)
- **`src/ergora/review/module_shape.py`**（410 行）
  - 公开符号：`wrapper()` (L36), `mangle_prefix()` (L93), `class Shape` (L136), `class Bindings` (L227), `measure()` (L364), `parameter_bundles()` (L382)，…（另 1 项）
- **`src/ergora/review/packets.py`**（400 行）
  - 公开符号：`slice_paths()` (L158), `premise_sha256()` (L212), `slice_binding()` (L225), `result_binding()` (L230), `summary()` (L236), `resolve_commits()` (L261)，…（另 7 项）
- **`src/ergora/review/partitions.py`**（531 行）
  - 公开符号：`class ReviewRange` (L32), `plan()` (L383), `plan_with_test_patches()` (L390), `read_plan()` (L454), `prepare_slice()` (L493)
- **`src/ergora/review/preflight.py`**（205 行）
  - 公开符号：`security_surface_touched()` (L24), `aggregate()` (L33), `binding()` (L45), `summarize()` (L121), `verify()` (L138), `read()` (L155)，…（另 1 项）
- **`src/ergora/review/sources.py`**（122 行）
  - 公开符号：`collect()` (L53), `read()` (L87), `inspect()` (L109)
- **`src/ergora/review/tiering.py`**（268 行）
  - 公开符号：`bundled()` (L32), `transfer_targets()` (L38), `workflow_label()` (L44), `validate_option()` (L51), `head_changes()` (L70), `analyze_packet_scope()` (L94)，…（另 5 项）
- **`src/ergora/review/topology.py`**（647 行）
  - 公开符号：`git_path()` (L32), `git_path_bytes()` (L37), `source_batches()` (L62), `sources()` (L83), `strongly_connected_components()` (L104), `module_name()` (L128)，…（另 13 项）

## `runtime`（4 个文件，1,981 行）

- **`src/ergora/runtime/budget_clock.py`**（99 行）
  - 公开符号：`class LeafClock` (L17), `read_clock()` (L57), `authorize()` (L62), `validate()` (L73), `remaining()` (L90)
- **`src/ergora/runtime/fixed_checks.py`**（26 行）
  - 公开符号：`original_check_evidence()` (L11)
- **`src/ergora/runtime/landlock.py`**（1816 行）
  - 公开符号：`class LandlockProbe` (L290), `class LandlockPolicy` (L310), `probe_landlock()` (L397), `executable_readonly_roots()` (L480), `build_policy()` (L517), `validate_acceptance_launcher_runtime()` (L636)，…（另 12 项）
- **`src/ergora/runtime/plugin_source.py`**（40 行）
  - 公开符号：`load_verified_source()` (L26)

## `runtime/gpu`（6 个文件，3,295 行）

- **`src/ergora/runtime/gpu/_cluster_contract.py`**（183 行）
  - 公开符号：`utc_now()` (L20), `sha256_bytes()` (L24), `validate_timeout()` (L28), `default_run_command()` (L34), `run_safely()` (L43), `validate_identifier()` (L58)，…（另 5 项）
- **`src/ergora/runtime/gpu/_cluster_k8s.py`**（263 行）
  - 公开符号：`class KubernetesAllocator` (L123)
- **`src/ergora/runtime/gpu/_cluster_slurm.py`**（256 行）
  - 公开符号：`class SlurmAllocator` (L118)
- **`src/ergora/runtime/gpu/cluster_allocators.py`**（247 行）
  - 公开符号：`default_plugin_directory()` (L45), `discover_allocators()` (L216)
- **`src/ergora/runtime/gpu/gpu_guard.py`**（586 行）
  - 公开符号：`class GuardAdmissionRefused` (L37), `run_owned_guard()` (L195), `main()` (L575)
- **`src/ergora/runtime/gpu/gpu_pool.py`**（1760 行）
  - 公开符号：`class PoolUnavailable` (L53), `validate_configuration()` (L326), `validate_lease_selection()` (L342), `guard_source_sha256()` (L363), `runtime_source_sha256()` (L368), `inventory_observation()` (L377)，…（另 6 项）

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

## `runtime/process`（9 个文件，2,439 行）

- **`src/ergora/runtime/process/detached_spawn.py`**（145 行）
  - 公开符号：`spawn_linux_subreaper_detached()` (L88)
- **`src/ergora/runtime/process/process_identity.py`**（260 行）
  - 公开符号：`verify_peer_uid()` (L17), `observe_process()` (L29), `identity()` (L38), `open_pidfd()` (L53), `send_signal_pidfd()` (L78), `signal_verified_leader_pidfd()` (L94)，…（另 2 项）
- **`src/ergora/runtime/process/process_streams.py`**（142 行）
- **`src/ergora/runtime/process/process_tree.py`**（124 行）
  - 公开符号：`prepare_supervised()` (L14), `reap_children()` (L107)
- **`src/ergora/runtime/process/processes.py`**（431 行）
  - 公开符号：`resolve_program()` (L25), `cancel_supervised()` (L36), `reset_supervised_cancel()` (L42), `run()` (L70)
- **`src/ergora/runtime/process/subreaper.py`**（468 行）
  - 公开符号：`pop_linux_subreaper_returncode()` (L23), `spawn_linux_subreaper_process()` (L144), `signal_linux_subreaper_stop()` (L391), `stop_linux_subreaper_process()` (L403)
- **`src/ergora/runtime/process/subreaper_child.py`**（493 行）
  - 公开符号：`set_parent_death_signal()` (L37)
- **`src/ergora/runtime/process/windows_command.py`**（99 行）
- **`src/ergora/runtime/process/windows_job.py`**（277 行）
  - 公开符号：`class Job` (L38), `spawn_in_process_job()` (L219), `class SyncIoCanceller` (L247)

## `storage`（13 个文件，4,658 行）

- **`src/ergora/storage/artifact_query.py`**（289 行）
  - 公开符号：`bounded_integer()` (L41), `select_query_target()` (L231)
- **`src/ergora/storage/artifacts.py`**（361 行）
  - 公开符号：`class EdgeIndexerSpec` (L36), `class ArtifactStore` (L53), `class VerifiedBlockFile` (L139), `handle_digest()` (L161), `validated_handles()` (L165), `class LocalReadOnlyArtifactStore` (L286)
- **`src/ergora/storage/assets.py`**（1143 行）
  - 公开符号：`class BundleCapacityError` (L30), `class WindowsReparsePointError` (L34), `check_document_tree()` (L38), `parse_json()` (L52), `observation_bytes()` (L75), `relative_path()` (L100)，…（另 28 项）
- **`src/ergora/storage/blobs.py`**（94 行）
  - 公开符号：`put_blob()` (L40), `get_blob()` (L72), `verify_blob()` (L84), `verify_blobs()` (L92)
- **`src/ergora/storage/candidate_exports.py`**（258 行）
  - 公开符号：`original_spec()` (L21), `class CandidateRecords` (L49), `creation()` (L153), `show()` (L164), `export_records()` (L183), `export_status()` (L217)，…（另 2 项）
- **`src/ergora/storage/cleanup.py`**（159 行）
  - 公开符号：`remove_tree_at()` (L127)
- **`src/ergora/storage/file_exchange.py`**（190 行）
  - 公开符号：`class ContractViolation` (L12), `require()` (L16), `identifier()` (L25), `safe_file()` (L30), `read_json()` (L50), `publish()` (L54)，…（另 1 项）
- **`src/ergora/storage/git.py`**（604 行）
  - 公开符号：`class GitLimits` (L39), `class GitOutput` (L47), `kill_session()` (L60), `drain_bounded()` (L68), `run_bounded()` (L119), `isolated_git_context()` (L217)，…（另 10 项）
- **`src/ergora/storage/git_repository.py`**（489 行）
  - 公开符号：`verify_ref_namespace_no_links()` (L316), `verify_worktree_git_dirs()` (L405)
- **`src/ergora/storage/run_context.py`**（62 行）
  - 公开符号：`compact_evidence()` (L9), `class ReviewBlob` (L23)
- **`src/ergora/storage/state.py`**（634 行）
  - 公开符号：`owner_epoch()` (L77), `open_database()` (L86), `unsupported_schema_message()` (L111), `is_transient_sqlite_error()` (L194), `peek_header_ids()` (L242), `tracked_connection()` (L252)，…（另 7 项）
- **`src/ergora/storage/urls.py`**（347 行）
  - 公开符号：`is_loopback()` (L27), `class ParsedHttpUrl` (L39), `parse_http_url()` (L96), `is_public_unicast_ip()` (L142), `require_public_host()` (L158), `redact_proxy_url()` (L172)，…（另 8 项）
- **`src/ergora/storage/verification_cache.py`**（28 行）
  - 公开符号：`current()` (L11), `scope()` (L17)
