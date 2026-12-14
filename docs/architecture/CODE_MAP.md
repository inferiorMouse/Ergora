# Auto-generated code map

English · [简体中文](../zh-CN/architecture/CODE_MAP.md) · [Module Map](module-map.md)

> **Do not edit manually.** Generated deterministically from `src/ergora/**/*.py` by `scripts/dev/gen_code_map.py` and verified by `tests/test_repo_governance.py`.
> Check this map before proposing new helpers, resolvers, CLI commands, or subsystems to avoid re-implementing existing capabilities.

- **Tracked Python modules**: `246` files (`99,971` lines)
- **Packages**: `(root)`, `agents`, `autopilot`, `configuration`, `data`, `definitions`, `development`, `evidence`, `execution`, `graph`, `improvement`, `interfaces`, `issues`, `operations`, `runtime`, `storage`

## `(root)` (4 files, 33 lines)

- **`src/ergora/__init__.py`** (3 lines) — Project-scoped collaboration and continuous improvement.
- **`src/ergora/__main__.py`** (4 lines)
- **`src/ergora/_paths.py`** (7 lines) — Physical roots shared by resource reads, process entrypoints and source identity.
- **`src/ergora/identity.py`** (19 lines) — Canonical JSON bytes used to bind stored and native receipts.
  - Public: `canonical_json_bytes()` (L7), `canonical_sha256()` (L12), `sha256_bytes()` (L17)

## `agents` (33 files, 21,047 lines)

- **`src/ergora/agents/__init__.py`** (0 lines)
- **`src/ergora/agents/a2a_client.py`** (419 lines) — Pure-stdlib A2A 1.0 JSON-RPC outbound client for Ergora peer delegation.
  - Public: `class A2AError` (L43), `class A2ATransportError` (L47), `class A2ARPCError` (L51), `class A2ATimeoutError` (L61), `require_positive_finite()` (L65), `check_origin_url()` (L72), ... (+7 more)
- **`src/ergora/agents/a2a_codex_peer.py`** (1032 lines) — Standalone loopback A2A 1.0 JSON-RPC peer wrapping an independent local Codex worker.
  - Public: `class CodexPeerConfig` (L111), `build_agent_card()` (L176), `class CodexPeerRuntime` (L377), `class CodexA2AServer` (L794), `main()` (L981)
- **`src/ergora/agents/active_fixed_check.py`** (436 lines) — Deliver one original fixed-check notice through a newly owned Codex App Server.
  - Public: `read_locator()` (L30), `command()` (L60), `run()` (L232), `receipt()` (L379)
- **`src/ergora/agents/artifact_query.py`** (81 lines) — Launch bounded artifact queries for Task MCP under an owned worker deadline.
  - Public: `class QueryOptions` (L18), `query_artifact()` (L42)
- **`src/ergora/agents/backend_adapters/__init__.py`** (0 lines)
- **`src/ergora/agents/backend_adapters/antigravity.py`** (1723 lines) — Antigravity CLI and restricted invocation policy.
  - Public: `cleanup_workspace_scratch_dir()` (L652), `class ReadonlyToolAudit` (L1087), `class AntigravityBackend` (L1146)
- **`src/ergora/agents/backend_adapters/base.py`** (350 lines) — Shared native Agent backend invocation contract.
  - Public: `class ProgressEvent` (L23), `class TokenUsage` (L31), `class ProviderMetrics` (L47), `class AdapterTelemetry` (L88), `token()` (L98), `complete_sum()` (L104), ... (+6 more)
- **`src/ergora/agents/backend_adapters/claude.py`** (165 lines) — Claude Code commands and structured result decoding.
  - Public: `class ClaudeCodeBackend` (L41)
- **`src/ergora/agents/backend_adapters/codex.py`** (782 lines) — Codex invocation and original native session evidence.
  - Public: `class CodexBackend` (L308)
- **`src/ergora/agents/backend_adapters/command.py`** (29 lines) — Configured command and stage protocol execution.
  - Public: `class CommandBackend` (L9)
- **`src/ergora/agents/backend_adapters/deepseek.py`** (481 lines) — DeepSeek Harness and headless CLI commands and results.
  - Public: `class DeepSeekHarnessBackend` (L169), `class DeepSeekCliBackend` (L366)
- **`src/ergora/agents/backend_adapters/headless.py`** (55 lines) — Shared process and event helpers for native headless CLIs.
  - Public: `read_events()` (L12), `headless_turn()` (L19), `check_headless_cwd()` (L39), `class HeadlessCliBackend` (L44)
- **`src/ergora/agents/backend_adapters/miniswe.py`** (57 lines) — Native mini-swe-agent driver commands.
  - Public: `class MiniSweBackend` (L14)
- **`src/ergora/agents/backend_adapters/quota.py`** (478 lines) — Narrow explicit provider quota / usage-limit / rate-limit failure classifier.
  - Public: `sanitize_excerpt()` (L167), `read_bounded_tail()` (L198), `read_bounded_file()` (L218), `iter_json_lines()` (L234), `match_quota_text()` (L289), `has_diagnostic_payload()` (L317), ... (+2 more)
- **`src/ergora/agents/backends.py`** (88 lines) — Resolve registered Agent tools to their native backend implementations.
  - Public: `supported_modes()` (L21), `enrich_model_catalog()` (L30), `supports_mode()` (L36), `scoped_mode()` (L41), `for_binding()` (L64), `attach_inference_routing()` (L75)
- **`src/ergora/agents/candidate_checks.py`** (257 lines) — Prepare and read an explicitly authorized independent fixed check operation.
  - Public: `main()` (L251)
- **`src/ergora/agents/check_operations.py`** (243 lines) — Bounded candidate-check admission, observation and cancellation.
  - Public: `task_fixed_candidate_check()` (L23), `task_fixed_check_proof()` (L35), `register_action_observers()` (L147), `authorize_candidate_check()` (L177), `candidate_check_status()` (L195), `stop_candidate_check()` (L204), ... (+3 more)
- **`src/ergora/agents/flow_map.py`** (78 lines) — Resolve and verify the original FlowMap producer for a workflow input.
  - Public: `class FlowMapBlocked` (L20), `flow_map_producers()` (L28), `validate_flow_map_payload()` (L57)
- **`src/ergora/agents/git_object_store.py`** (2111 lines) — Zero-copy Git-object store, bounded Git worker lifecycle, and Unix-socket proxy server.
  - Public: `line_break_count()` (L71), `class GitObjectProxyServer` (L1633)
- **`src/ergora/agents/graphs.py`** (2792 lines) — Execute and observe explicitly selected standalone graphs through original leaf runs.
  - Public: `class PinnedFixedReview` (L50), `bounded_json()` (L110), `leaf_result_schema()` (L147), `class GraphLeafInputs` (L238), `class RoundOptions` (L1443), `select_graph_leaf_binding()` (L1489), ... (+8 more)
- **`src/ergora/agents/invocation.py`** (1138 lines) — Agent capabilities and native invocations, independent of workflow templates.
  - Public: `validate_stage_timing()` (L160), `write_stage_timing()` (L176), `build_pre_launch_stage_timing()` (L183), `binding_for()` (L893), `validate_binding()` (L899), `executable()` (L903), ... (+3 more)
- **`src/ergora/agents/job_gpu.py`** (121 lines) — Admit a frozen local GPU lease and verify release against the original guard.
  - Public: `selected_pool()` (L14), `lease()` (L32), `class UnverifiedGpuRelease` (L64), `verify_release()` (L68)
- **`src/ergora/agents/job_readback.py`** (258 lines) — Own one independently guarded native read for a frozen Campaign task.
  - Public: `class CampaignReadback` (L36)
- **`src/ergora/agents/job_tool.py`** (720 lines) — Operator-selected JobRunner operations for frozen workflow tool nodes.
  - Public: `is_blackbox()` (L45), `blackbox_identity()` (L49), `attempt_bytes()` (L56), `prepare()` (L88), `artifact_grant_paths()` (L182), `verify_blackbox_output()` (L199), ... (+7 more)
- **`src/ergora/agents/mcp.py`** (3072 lines) — Per-call MCP projection of fixed declared resources; no workspace or host-path tools.
  - Public: `check_available()` (L171), `uninlined_skill_attachments()` (L191), `text_only_skill_attachment_remediation()` (L219), `text_only_skill_attachment_diagnostic()` (L260), `scope_resources()` (L287), `verify_repo_materialization()` (L414), ... (+26 more)
- **`src/ergora/agents/packaging_consultation.py`** (110 lines) — The original supervised packaging question and the reply it can consume.
  - Public: `binding()` (L14), `requester_task()` (L55), `request()` (L65), `task()` (L80), `reply()` (L86), `verify()` (L106)
- **`src/ergora/agents/recipient.py`** (256 lines) — Deliver original result and assignment wake intents to their authorized local recipients.
  - Public: `class CodexRecipient` (L37)
- **`src/ergora/agents/recipient_gate.py`** (471 lines) — Bind a local native continuation to its original Campaign readback and STOP fence.
  - Public: `class RecipientBlocked` (L52), `require_supported_recipient()` (L56), `require_payload_support()` (L61), `verified_source()` (L66), `check_wake_commands()` (L97), `verified_receipt_recovery()` (L105), ... (+9 more)
- **`src/ergora/agents/replay.py`** (86 lines) — Execute a frozen workflow case against a metered model and original tool fixtures.
  - Public: `run_case()` (L11)
- **`src/ergora/agents/review_requests.py`** (486 lines) — Bind complete review sources to original, independently callable leaf inputs.
  - Public: `task_identity()` (L53), `prepare_graph_task()` (L90), `prepare()` (L125), `verify()` (L138), `prepare_finding()` (L235), `report()` (L388), ... (+1 more)
- **`src/ergora/agents/runs.py`** (2552 lines) — Independent Agent invocations, frozen context and durable run records.
  - Public: `attempt_artifact_paths()` (L68), `run_agent()` (L197), `check_restricted_permissions()` (L244), `preflight_graph_leaf()` (L378), `check_input()` (L392), `task_mcp_grant_digest()` (L425), ... (+25 more)
- **`src/ergora/agents/workflow_tools.py`** (120 lines) — Installed tool operations shared by standalone graph execution and its catalog.
  - Public: `operation_identity()` (L17), `resolve()` (L46), `is_read_only_analyzer()` (L53), `catalog_nodes()` (L59), `admit_tools()` (L92)

## `autopilot` (72 files, 30,680 lines)

- **`src/ergora/autopilot/__init__.py`** (1 lines)
- **`src/ergora/autopilot/_acceptance.py`** (303 lines) — Aggregate verified leaf receipts, review provenance and acceptance checks.
  - Public: `build_acceptance_report()` (L246), `incumbent_fields()` (L299)
- **`src/ergora/autopilot/_admission.py`** (509 lines) — Evaluate evidence trust and bind leaf membership, permissions and review requirements.
  - Public: `build_advisory_blocker_item()` (L27), `evaluate_evidence_trust()` (L140), `evaluate_run_evidence_trust()` (L175), `admission_report()` (L203), `frozen_review_requirement()` (L269), `require_unique_leaf_paths()` (L278), ... (+9 more)
- **`src/ergora/autopilot/_agent_receipts.py`** (1029 lines) — Read original Agent receipts and derive verdicts bound to the frozen leaf input.
  - Public: `class ReceiptVerificationError` (L46), `class VerifiedLeafReceipt` (L56), `response_text()` (L64), `classify_verdict_token()` (L70), `extract_dict_fields()` (L81), `extract_structured_fields()` (L104), ... (+28 more)
- **`src/ergora/autopilot/_capacity.py`** (124 lines) — Estimate prompt headroom and admit packet delivery within compiled limits.
  - Public: `compute_leaf_prompt_budget()` (L13), `freeze_packet_diff_delivery_plan()` (L44), `compute_initial_prompt_budgets()` (L75), `prompt_headroom_diagnostics()` (L91), `check_initial_prompt_capacity()` (L110)
- **`src/ergora/autopilot/_checkpoints.py`** (301 lines) — Checkpoint gates, deadlines, cursor selection and node release.
  - Public: `resolve_checkpoint_target()` (L19), `resolve_checkpoint_map()` (L39), `gate_for_leaf()` (L57), `external_action()` (L64), `action_digest()` (L72), `require_action_approval()` (L76), ... (+11 more)
- **`src/ergora/autopilot/_completion.py`** (349 lines) — Verify completed work, independent acceptance and final approval against admission.
  - Public: `verify_completed_workspace_leaf()` (L17), `load_admitted_acceptance_command()` (L105), `verify_completed_acceptance_command()` (L157), `verify_report_reviewer_verdicts()` (L209), `is_readonly_reviewless_auto_eligible()` (L257), `class Approval` (L274), ... (+4 more)
- **`src/ergora/autopilot/_decisions.py`** (566 lines) — Bind operator requests to the active decision and apply approved transitions.
  - Public: `checkpoint_still_gates_pending()` (L29), `checkpoint_scope()` (L57), `release_pending_checkpoint_if_unblocked()` (L88), `apply_final_decision()` (L143), `apply_node_decision()` (L194), `apply_decision()` (L527), ... (+1 more)
- **`src/ergora/autopilot/_dispatch.py`** (245 lines) — Authorize dispatch and recover pending reservations before sending work.
  - Public: `prepare_tickets_locked()` (L204)
- **`src/ergora/autopilot/_events.py`** (291 lines) — Ordered, bounded progress events committed to the run database.
  - Public: `leaf_resource_meter()` (L61), `generation()` (L74), `insert()` (L80), `notify()` (L92), `append_event()` (L99), `append_leaf_completed_event()` (L126), ... (+5 more)
- **`src/ergora/autopilot/_evidence.py`** (88 lines) — Run-owned storage and Task MCP transport for frozen operator evidence.
  - Public: `split_attachment()` (L18), `task_mcp_parts()` (L35), `publish()` (L49), `compact()` (L58), `expand()` (L67)
- **`src/ergora/autopilot/_feedback.py`** (317 lines) — Validate required flow maps and extract bounded blocker references from leaf results.
  - Public: `extract_flow_map_identities()` (L44), `class FlowMapBlockError` (L65), `extract_advisory_blockers_for_leaf()` (L271)
- **`src/ergora/autopilot/_grants.py`** (221 lines) — Register and authenticate bounded external inputs and upstream artifact grants.
  - Public: `spilled_context()` (L25), `spilled_evidence()` (L34), `external_context()` (L76), `register_spilled_upstream()` (L95), `verify_spilled_upstream_grants()` (L166), `verify_workspace_artifact_grants()` (L190)
- **`src/ergora/autopilot/_handoff_acceptance.py`** (216 lines) — Authenticate run acceptance, evidence trust and frozen manifest identity.
  - Public: `handoff_approval()` (L128)
- **`src/ergora/autopilot/_handoff_evidence.py`** (335 lines) — Validate operator evidence packets, file digests and next-round input eligibility.
- **`src/ergora/autopilot/_handoff_files.py`** (227 lines) — Validate handoff identifiers, normalized paths and bounded record values.
- **`src/ergora/autopilot/_handoff_payloads.py`** (209 lines) — Build non-authorizing training and development payloads from accepted receipts.
- **`src/ergora/autopilot/_handoff_receipts.py`** (299 lines) — Verify original attempts, ordered dependencies and handoff review coverage.
- **`src/ergora/autopilot/_invocation.py`** (469 lines) — Launch agent and custom backends, monitor liveness and capture writer outcomes.
  - Public: `execute_dispatch_unlocked()` (L422)
- **`src/ergora/autopilot/_outcomes.py`** (343 lines) — Verify native results and classify timeouts, transport failures and custom outcomes.
  - Public: `class LeafVerificationTarget` (L23), `outcome_from_custom_runner()` (L76), `transport_drop()` (L211), `native_transport_drop()` (L215), `inspect_verified_leaf_outcome()` (L315)
- **`src/ergora/autopilot/_owner_receipts.py`** (400 lines) — Bounded coordinator receipts for owner-backed Autopilot runs.
  - Public: `clock_domain()` (L31), `admission_clock()` (L75), `require_manual_final()` (L91), `admit()` (L96), `require_clock()` (L114), `history()` (L119), ... (+6 more)
- **`src/ergora/autopilot/_patches.py`** (274 lines) — Decode Git paths, index packet patches and enforce workspace exclusions.
  - Public: `diff_index()` (L216), `check_workspace_capture_exclusions_for_receipt()` (L251)
- **`src/ergora/autopilot/_pauses.py`** (364 lines) — Derive operator choices and publish final and leaf checkpoint summaries.
  - Public: `pause_at_leaf()` (L296)
- **`src/ergora/autopilot/_preverify.py`** (353 lines) — Detect changes between independent receipt verification and locked settlement.
  - Public: `class PreverifyStaleError` (L22), `preverify_round_workspace_evidence()` (L254), `entry_capture_key()` (L319), `verify_entry_capture()` (L337)
- **`src/ergora/autopilot/_progression.py`** (342 lines) — Archive rounds, schedule revisions and settle benchmark evidence.
  - Public: `begin_next_round()` (L76), `finalize_stopped()` (L115), `verify_benchmark_history()` (L164)
- **`src/ergora/autopilot/_projections.py`** (1778 lines) — Host-projected per-leaf input scoping for reviewer factual manifests and blind problem briefs.
  - Public: `feedback_note_visible_for_reviewer()` (L147), `render_advisory_blocker_lines()` (L159), `dispatch_notes()` (L173), `reviewer_feedback_guard()` (L182), `render_factual_tail_lines()` (L193), `render_factual_tail_bytes()` (L212), ... (+31 more)
- **`src/ergora/autopilot/_provenance.py`** (519 lines) — Quota fallback decision validation and declared-vs-effective reviewer provenance.
  - Public: `read_admitted_leaf_bindings()` (L25), `declared_leaf_binding()` (L48), `verified_leaf_fallback_decision()` (L311), `build_leaf_provenance_entry()` (L339), `verify_report_review_provenance()` (L377), `validate_fallback_binding()` (L442), ... (+2 more)
- **`src/ergora/autopilot/_receipts.py`** (27 lines) — Verify completed leaves against the original Agent run or tool operation.
  - Public: `verify_leaf()` (L9)
- **`src/ergora/autopilot/_records.py`** (103 lines) — Address a run's database from its frozen artifact directory.
  - Public: `class StaleEpochError` (L21), `retry_stale_epoch()` (L26), `check_stop()` (L38), `database()` (L53), `admission()` (L59), `projection()` (L66), ... (+2 more)
- **`src/ergora/autopilot/_rollback.py`** (309 lines) — Resolve and restore operator-selected rollback targets from verified historical captures.
- **`src/ergora/autopilot/_rounds.py`** (286 lines) — Bind trial roles and replay immutable Autopilot round archives.
  - Public: `admission_coverage()` (L26), `class TrialSlots` (L37), `trial_slots()` (L43), `incumbent_at()` (L58), `stagnation_advisory()` (L107), `experiment_ledger()` (L126), ... (+5 more)
- **`src/ergora/autopilot/_routing.py`** (240 lines) — Select admitted backends, bound compilation and freeze prompt capacity.
  - Public: `verify_run_binding()` (L26), `class LeafAdmissionRejectionError` (L34), `class LeafTask` (L75), `routing_for_leaf()` (L159), `validate_codex_routing()` (L228)
- **`src/ergora/autopilot/_scheduler.py`** (2138 lines) — Durable Autopilot reservations, checkpoint gates, settlement and recovery.
  - Public: `extract_leaves()` (L69), `verify_dispatch_leaves()` (L136), `observe_in_flight_for_stop()` (L249), `finalize_stopping_if_idle()` (L276), `refresh_tool_attempts()` (L646), `refresh_workspace_attempts()` (L654), ... (+7 more)
- **`src/ergora/autopilot/_settlement.py`** (265 lines) — Settle candidate trials, verify incumbents and advance the bounded loop.
  - Public: `record_reconciliation()` (L30), `verify_settled_incumbent()` (L160), `finish_round_or_loop()` (L215)
- **`src/ergora/autopilot/_snapshots.py`** (624 lines) — Admit operator evidence, packet material and task context within the run budget.
  - Public: `class AdmissionSections` (L31), `snapshot_initial_context()` (L546)
- **`src/ergora/autopilot/_sources.py`** (459 lines) — Freeze source excerpts and probe repository case sensitivity for projection rules.
  - Public: `read_repo_text()` (L138), `record_repo_view_ci_dirs()` (L387), `lesson_scope()` (L406), `admission_repo_scope()` (L412), `freeze_repo_view()` (L430)
- **`src/ergora/autopilot/_staging.py`** (192 lines) — Compile and stage complete input sets within the remaining wall budget.
- **`src/ergora/autopilot/_store.py`** (344 lines) — SQLite run transactions, fencing, stop controls and run directory allocation.
  - Public: `remember_runner_outcome()` (L62), `live_runner_outcome()` (L70), `validate_run_id()` (L84), `runs_dir()` (L90), `run_dir()` (L95), `state_lock()` (L105), ... (+15 more)
- **`src/ergora/autopilot/_task_context.py`** (490 lines) — Bind the shared task opening to projected context, host checks and workspace evidence.
  - Public: `verify_settled_workspace_captures_for_leaf()` (L197), `shared_task_prefix()` (L410)
- **`src/ergora/autopilot/_tasks.py`** (349 lines) — Compose leaf tasks and validate projected sections during reservation recovery.
  - Public: `build_leaf_task()` (L123), `class OpeningAttempt` (L181), `verify_opening_rendering()` (L196), `verify_leaf_task_prefix()` (L232)
- **`src/ergora/autopilot/_tickets.py`** (569 lines) — Verify timeout grants and reserve dispatch identities, routes and deadlines.
  - Public: `leaf_cap_is_binding()` (L35), `compute_leaf_timeouts()` (L41), `remaining_wall_seconds()` (L58), `class TicketBinding` (L266), `bind_tickets()` (L271)
- **`src/ergora/autopilot/_types.py`** (254 lines) — Shared constants, dataclasses, and clock helpers for the Autopilot engine.
  - Public: `class AutopilotConflictError` (L57), `class AutopilotNotFoundError` (L61), `class StartOptions` (L66), `class DecisionOptions` (L99), `class CheckpointOptions` (L119), `class ExecContext` (L129), ... (+6 more)
- **`src/ergora/autopilot/_upstream.py`** (475 lines) — Resolve producer receipts and fit direct, spilled and transitive evidence.
  - Public: `render_original_upstream()` (L67), `render_spilled_upstream()` (L111), `format_upstream_evidence()` (L426)
- **`src/ergora/autopilot/_views.py`** (378 lines) — Select authorized repository, packet and workspace views for each leaf.
  - Public: `verify_workspace_repo_ref()` (L98), `class WorkspaceViews` (L133), `is_candidate_reviewer()` (L216), `is_round_planner()` (L222), `class PlanningInputs` (L227), `planning_inputs()` (L236), ... (+1 more)
- **`src/ergora/autopilot/benchmark.py`** (647 lines) — Frozen benchmark inputs, paired measurements and receipt-backed round decisions.
  - Public: `slots()` (L70), `validate_grant()` (L84), `read_round()` (L161), `seed_reference()` (L171), `paired_bootstrap()` (L186), `data_argument()` (L212), ... (+9 more)
- **`src/ergora/autopilot/engine.py`** (1849 lines) — Autopilot DAG execution engine facade with pluggable per-node human checkpoints.
  - Public: `bind_start_options()` (L129), `start_run()` (L1141), `class DistillSynthesisOptions` (L1341), `distill_terminal_lessons()` (L1364), `advance_run()` (L1428), `retry_failed_run()` (L1441), ... (+12 more)
- **`src/ergora/autopilot/experiment_cards.py`** (172 lines) — Validate and round-trip experiment cards as inert JSON or fenced Markdown.
  - Public: `format_experiment_cards()` (L108), `validate_ceiling()` (L113), `parse_loop_feedback()` (L130), `parse_experiment_cards()` (L162)
- **`src/ergora/autopilot/external_ops.py`** (257 lines) — Durable submission and recovery of provider-owned Jobs.
  - Public: `operation_for_attempt()` (L42), `class ExternalRequest` (L51), `begin_external_operation()` (L94), `job_handle()` (L123), `bind_external_handle()` (L141), `job_submit()` (L151), ... (+2 more)
- **`src/ergora/autopilot/gpu_job_owner.py`** (55 lines) — Give a detached local GPU Job its own long-lived guard owner on Linux.
- **`src/ergora/autopilot/handoff.py`** (497 lines) — Export and inspect accepted proposals and attach operator execution evidence.
  - Public: `class EvidenceSubmission` (L37), `export_execution_handoff()` (L82), `inspect_handoff()` (L238), `list_handoffs()` (L261), `attach_execution_evidence()` (L298), `verify_evidence_packet()` (L389), ... (+1 more)
- **`src/ergora/autopilot/observer_input.py`** (886 lines) — Read complete original Autopilot telemetry without acquiring a run lock.
  - Public: `read()` (L223), `lesson_evidence()` (L840)
- **`src/ergora/autopilot/profiles.py`** (1236 lines) — Declarative Autopilot configuration parsing and reusable profile storage.
  - Public: `ensure_safe_dir()` (L174), `validate_profile_name()` (L191), `validate_checkpoint_target()` (L200), `looks_like_credential_key()` (L211), `declared_budget()` (L310), `timeout_ceiling()` (L321), ... (+22 more)
- **`src/ergora/autopilot/slice_metrics.py`** (197 lines) — Committed workspace deltas and the slice policy frozen at development admission.
  - Public: `development_policy()` (L37), `class SliceEndpoints` (L134), `change_metrics()` (L140), `current_metrics()` (L179), `budget_exceeded()` (L184), `status_advisory()` (L195)
- **`src/ergora/autopilot/supervisor.py`** (763 lines) — Conversational template Supervisor backed by persistent Autopilot state.
  - Public: `class OpenSessionOptions` (L61), `class TurnContext` (L72), `validate_session_id()` (L80), `load_session()` (L140), `list_sessions()` (L149), `open_session()` (L183), ... (+4 more)
- **`src/ergora/autopilot/tool_nodes.py`** (559 lines) — Frozen tool selections and exact-operation readback for checkpointed graphs.
  - Public: `class ToolEnded` (L36), `grant_clock()` (L49), `remaining_budget()` (L55), `submit_exploratory_probe()` (L68), `selection()` (L113), `request()` (L120), ... (+11 more)
- **`src/ergora/autopilot/workspace/__init__.py`** (0 lines)
- **`src/ergora/autopilot/workspace/acceptance.py`** (287 lines) — Host acceptance, post-command observations and durable outcome recording.
- **`src/ergora/autopilot/workspace/capture.py`** (372 lines) — Observe a writer attempt, run independent acceptance and seal evidence.
  - Public: `capture_round_evidence()` (L185), `render_workspace_receipt_lines()` (L313)
- **`src/ergora/autopilot/workspace/cleanup.py`** (200 lines) — Identity-checked, descriptor-bounded cleanup of materialized trees.
- **`src/ergora/autopilot/workspace/drops.py`** (464 lines) — Bounded discovery, prioritization and race-safe sampling of dropped evidence.
  - Public: `create_round_evidence_dir()` (L47), `round_evidence_dir()` (L70)
- **`src/ergora/autopilot/workspace/evidence.py`** (231 lines) — Publish read-only evidence members and verify their indexed grants.
  - Public: `evidence_handles()` (L106)
- **`src/ergora/autopilot/workspace/helper.py`** (469 lines) — Bounded repository helper launch, pipe draining and descendant cleanup.
  - Public: `class HelperLimits` (L99)
- **`src/ergora/autopilot/workspace/identity.py`** (333 lines) — Workspace authority, locking, path identity and Git observations.
  - Public: `class NoSurvivingWork` (L46), `class CaptureStoppedError` (L50), `class CaptureTimeoutError` (L54), `class CaptureRequest` (L59), `is_workspace_leaf()` (L78), `workspace_authorized()` (L94), ... (+6 more)
- **`src/ergora/autopilot/workspace/manifest.py`** (213 lines) — Observe worktree contents and compare the complete manifest with the candidate.
- **`src/ergora/autopilot/workspace/objects.py`** (293 lines) — Authenticate Git objects and materialize an isolated acceptance tree.
- **`src/ergora/autopilot/workspace/recovery.py`** (298 lines) — Reconcile abandoned acceptance processes and scratch material before resuming.
  - Public: `has_pending_acceptance_artifacts()` (L247), `reconcile_run_acceptance_artifacts()` (L258), `reconcile_stopped_writer()` (L277)
- **`src/ergora/autopilot/workspace/report.py`** (391 lines) — Fit and index bounded review material and structured path inventories.
  - Public: `class DiffSections` (L60), `class GitSummary` (L293), `receipt_binding()` (L370)
- **`src/ergora/autopilot/workspace/repository.py`** (415 lines) — Isolated repository snapshot publication, reuse and deletion by verified identity.
- **`src/ergora/autopilot/workspace/rollback.py`** (594 lines) — Verify branch, index and ignored paths and protect abandoned commits through rollback.
  - Public: `class WorkspaceRollbackRequest` (L32), `class RollbackGitResult` (L47), `rollback_intent_path()` (L59), `has_pending_rollback_intent()` (L64), `clear_rollback_intent()` (L69), `verify_workspace_clean_for_admission()` (L277), ... (+4 more)
- **`src/ergora/autopilot/workspace/sandbox.py`** (420 lines) — Isolated acceptance environment, launcher handshake and process lifecycle.
  - Public: `class AcceptanceLaunch` (L91), `probe_acceptance_host_sandbox()` (L226), `should_skip_candidate_git_for_acceptance()` (L233)
- **`src/ergora/autopilot/workspace/seal.py`** (430 lines) — Publish sealed captures, recover interrupted outcomes and verify receipts.
  - Public: `class CaptureExpectations` (L330), `load_verified_round_capture()` (L351), `verify_saved_workspace_capture_matches()` (L408)
- **`src/ergora/autopilot/workspace/supervision.py`** (178 lines) — Acceptance process ownership, marker-based termination and recovery records.

## `configuration` (12 files, 2,210 lines)

- **`src/ergora/configuration/__init__.py`** (0 lines)
- **`src/ergora/configuration/bindings.py`** (124 lines) — Validate project layer bindings using their component and domain contracts.
  - Public: `validate_agent_binding()` (L26), `validate_kernel_binding()` (L47), `validate_tracker_binding()` (L60), `development_snapshot()` (L88), `validate_binding()` (L103)
- **`src/ergora/configuration/catalog.py`** (294 lines) — Built-in component descriptions, shared by configuration consumers.
  - Public: `resolve_binding()` (L30), `antigravity_model_effort_info()` (L90), `minimum_effort_model()` (L101), `validate_antigravity_model_effort()` (L113), `tool_effort_spec()` (L140), `switched_minimum_effort()` (L225), ... (+2 more)
- **`src/ergora/configuration/document_yaml.py`** (72 lines) — Bounded safe YAML parsing for first-party documents.
  - Public: `load_document_yaml()` (L32)
- **`src/ergora/configuration/installation.py`** (10 lines) — Resolve the registered execution installation.
  - Public: `validate_installation()` (L6)
- **`src/ergora/configuration/projects.py`** (186 lines) — Versioned project ownership and tool choices.
  - Public: `new_document()` (L18), `create()` (L35), `list_projects()` (L45), `effective_configuration()` (L50), `native_authority_revision()` (L74), `bind()` (L90), ... (+2 more)
- **`src/ergora/configuration/registration_files.py`** (73 lines) — Inspect and publish the exact files selected by an execution registration.
  - Public: `registration_paths()` (L12), `registration_io()` (L18)
- **`src/ergora/configuration/registrations.py`** (542 lines) — Unified project registration and recoverable, one-way reference publication.
  - Public: `publication_files()` (L118), `published_project()` (L150), `publication_identity()` (L198), `register()` (L387), `preview_import()` (L480), `apply_import()` (L485), ... (+2 more)
- **`src/ergora/configuration/role_contracts.py`** (14 lines) — Role requirements for project registrations and standalone agent runs.
  - Public: `agent_contract()` (L10)
- **`src/ergora/configuration/routing.py`** (405 lines) — Multi-agent backend & model routing matrix, previews, and atomic switching.
  - Public: `model_catalog()` (L79), `template_roles()` (L94), `apply_tool_effort()` (L104), `parse_tool_kv()` (L118), `parse_role_spec()` (L131), `role_matrix()` (L170), ... (+5 more)
- **`src/ergora/configuration/validation.py`** (308 lines) — Shared JSON structures; domain checks and content identities stay with their owners.
  - Public: `validate()` (L304)
- **`src/ergora/configuration/verification.py`** (182 lines) — Registration-owned fixed CPU verification check declarations and snapshots.
  - Public: `sha()` (L23), `capacity()` (L27), `require_fields()` (L39), `require_digest()` (L44), `require_check_id()` (L49), `value_bytes()` (L54), ... (+4 more)

## `data` (3 files, 357 lines)

- **`src/ergora/data/drivers/deepseek.py`** (224 lines) — Runs in the optional pinned SDK environment; no Ergora imports or scheduler.
  - Public: `call_directory()` (L18), `native_history_page()` (L36), `installed_versions()` (L135), `verify_mcp_tools()` (L142), `main()` (L162)
- **`src/ergora/data/drivers/forge.py`** (66 lines) — Fixed-version ForgeKernel API bridge; execute in its own Python environment.
  - Public: `main()` (L17)
- **`src/ergora/data/drivers/mini.py`** (67 lines) — Runs in the optional mini-swe-agent environment; no Ergora imports required.
  - Public: `class ManagedLocalEnvironment` (L17), `main()` (L29)

## `definitions` (7 files, 3,695 lines)

- **`src/ergora/definitions/__init__.py`** (0 lines)
- **`src/ergora/definitions/agents.py`** (89 lines) — Static specialist recipes: verified bundles and an immutable-version library.
  - Public: `result_schema()` (L12), `validate_result()` (L20), `validate_admission()` (L35), `inspect_bundle()` (L45), `library()` (L52), `import_bundle()` (L57), ... (+6 more)
- **`src/ergora/definitions/bundles.py`** (601 lines) — Verified resource packages and immutable libraries for Agent and Workflow definitions.
  - Public: `read_json()` (L43), `convert_document()` (L50), `resource_changes_from_directory()` (L85), `check_path_spellings()` (L111), `inspect_bundle()` (L121), `shared_skill_sources()` (L176), ... (+2 more)
- **`src/ergora/definitions/graph_contracts.py`** (86 lines) — Static workflow graph route errors and fixed-check review topology contracts.
  - Public: `class RouteBlocked` (L6), `fixed_check_review()` (L14), `candidate_check_reviewer()` (L49)
- **`src/ergora/definitions/packages.py`** (307 lines) — Exact workflow dependency locks and offline definition installation.
  - Public: `write_lock()` (L121), `write_preset_lock()` (L126), `sync()` (L276)
- **`src/ergora/definitions/skills.py`** (171 lines) — Agent Skills assets, content identities and atomic version-head history.
  - Public: `parse_leaf_selector()` (L24), `metadata()` (L37), `parse_metadata()` (L41), `versions()` (L56), `get()` (L69), `diff()` (L82), ... (+4 more)
- **`src/ergora/definitions/workflows.py`** (2441 lines) — Static, bounded composition; no model calls, scheduler, or execution authorization.
  - Public: `bundled_skill_ids()` (L190), `preset_bundle_sha256()` (L195), `preset_reference()` (L200), `inspect_preset_catalog()` (L307), `preset_leaf_projections_for_preset()` (L337), `preset_leaf_projections_for_root()` (L397), ... (+49 more)

## `development` (11 files, 2,257 lines)

- **`src/ergora/development/__init__.py`** (0 lines)
- **`src/ergora/development/dags.py`** (200 lines) — Review dependencies and input port projections for a frozen workflow graph.
  - Public: `require_root_task()` (L9), `class ReviewDAG` (L25)
- **`src/ergora/development/review/__init__.py`** (0 lines)
- **`src/ergora/development/review/findings.py`** (98 lines) — Interpret engineering review responses without losing dissent or usable siblings.
  - Public: `engineering()` (L15), `response_binding()` (L19), `valid_file()` (L23), `displayable()` (L35), `interpret()` (L45), `contract_fields()` (L79), ... (+2 more)
- **`src/ergora/development/review/hotspot_tool.py`** (186 lines) — Run and read the bounded hotspot report against one original local review packet.
  - Public: `render()` (L37), `main()` (L46), `packet_selection()` (L70), `request_from_packet()` (L74), `prepare()` (L87), `run()` (L105), ... (+2 more)
- **`src/ergora/development/review/hotspots.py`** (694 lines) — Offline pure-stdlib Python diff-hunk AST branch-hotspot analysis for review packets.
  - Public: `format_hotspots_json()` (L554), `analyze_review_packet()` (L630)
- **`src/ergora/development/review/ledger.py`** (192 lines) — Immutable engineering review observations and explicit cross-candidate dispositions.
  - Public: `location_fingerprint()` (L65), `latest()` (L74), `blocker_owners()` (L91), `settled()` (L96), `assigned()` (L108), `validate_followup()` (L129), ... (+4 more)
- **`src/ergora/development/review/packets.py`** (245 lines) — State-free local source review material; never formal candidate approval.
  - Public: `resolve_commits()` (L144), `prepare()` (L159), `read()` (L225), `verify()` (L243)
- **`src/ergora/development/review/partitions.py`** (379 lines) — Plan advisory review slices from immutable local Git objects.
  - Public: `class ReviewRange` (L31), `plan()` (L340)
- **`src/ergora/development/review/preflight.py`** (163 lines) — Offline normalization of operator-supplied review evidence.
  - Public: `security_surface_touched()` (L23), `binding()` (L32), `summarize()` (L91), `verify()` (L102), `read()` (L113), `import_preflight()` (L133)
- **`src/ergora/development/review/sources.py`** (100 lines) — Read-only native review observations linked to the original local source packet.
  - Public: `collect()` (L50), `read()` (L81)

## `evidence` (5 files, 1,940 lines)

- **`src/ergora/evidence/__init__.py`** (0 lines)
- **`src/ergora/evidence/agent_sources.py`** (239 lines) — Original Agent artifacts and native source records, without invocation authority.
  - Public: `class RunNotFound` (L26), `class ArtifactCapacityError` (L30), `class ArtifactIdentityError` (L34), `observation_failure()` (L38), `sync_descriptor()` (L52), `record()` (L60), ... (+14 more)
- **`src/ergora/evidence/handoff.py`** (334 lines) — Portable evidence bytes and internal identities; no workflow replay or execution.
  - Public: `outcome_reference_state()` (L48), `create()` (L142), `verify()` (L283), `evidence()` (L288)
- **`src/ergora/evidence/mcp_cleanup.py`** (1263 lines) — Bounded MCP audit and original process cleanup evidence.
  - Public: `check_scope_capacity()` (L46), `read_scope()` (L59), `launch_scope()` (L80), `launch_tools()` (L94), `parse_audit_events()` (L171), `verify_cleanup()` (L227), ... (+11 more)
- **`src/ergora/evidence/original_jobs.py`** (104 lines) — Read original Temporal jobs and their registered filesystem receipts.
  - Public: `main()` (L96)

## `execution` (8 files, 1,751 lines)

- **`src/ergora/execution/__init__.py`** (0 lines)
- **`src/ergora/execution/capabilities.py`** (60 lines) — Execution controls observed on the current host.
  - Public: `execution_capability_matrix()` (L27)
- **`src/ergora/execution/fixed_check_jobs.py`** (525 lines) — Original job publication, with a dedicated owner for budgeted native jobs.
  - Public: `ledger()` (L42), `claim()` (L49), `class CandidateCheckJob` (L60), `require_budget_owner()` (L422), `load_job()` (L441), `pending_job()` (L446), ... (+5 more)
- **`src/ergora/execution/fixed_checks.py`** (274 lines) — Run and validate fixed candidate observations inside an admitted native job.
  - Public: `check_adapter()` (L25), `decode_check_request()` (L32), `operation_scope()` (L59), `check_context()` (L65), `check_workspace()` (L71), `read_record()` (L75), ... (+8 more)
- **`src/ergora/execution/process_monitor.py`** (222 lines)
  - Public: `child_environment()` (L26), `mapped_command()` (L61), `snapshot()` (L66), `stop()` (L85), `run()` (L98)
- **`src/ergora/execution/registered.py`** (101 lines)
  - Public: `class Blocked` (L23), `require()` (L27), `read()` (L32), `write()` (L36), `slug()` (L46), `digest()` (L51), ... (+4 more)
- **`src/ergora/execution/sandbox.py`** (192 lines)
  - Public: `container_identity()` (L16), `process_deadline()` (L33), `class Sandbox` (L54)
- **`src/ergora/execution/verification.py`** (377 lines) — Frozen CPU text observations, independent of application state and executors.
  - Public: `validate_readback_source()` (L53), `validate_fixed_check_source()` (L69), `validate_fixed_check_locator()` (L86), `fixed_check_receipt_name()` (L99), `subject()` (L106), `script_input()` (L114), ... (+8 more)

## `graph` (15 files, 4,690 lines)

- **`src/ergora/graph/__init__.py`** (0 lines)
- **`src/ergora/graph/acceptance_contracts.py`** (192 lines) — Evidence identities, successor obligations, waits and resource releases.
  - Public: `safe_id()` (L42), `sha256()` (L46), `nonblank_text()` (L50), `git_oid()` (L54), `validate_human_approval_requirement()` (L58), `evidence_ref_id()` (L65), ... (+9 more)
- **`src/ergora/graph/acceptance_projection.py`** (439 lines) — Successor claim commands, owner-verified resource fences, and deterministic acceptance projection.
  - Public: `claim_record_name()` (L29), `claim_intent()` (L33), `validate_claim_command()` (L42), `claim_receipt()` (L95), `require_claim_receipt()` (L128), `verified_readback_resource_releases()` (L159), ... (+1 more)
- **`src/ergora/graph/decision_receipts.py`** (376 lines) — Acceptance contract validation, evidence references, successor intents, and decision commands.
  - Public: `validate_acceptance_contracts()` (L40), `fixed_check_publisher_actor()` (L118), `fixed_check_acceptance_decision()` (L122), `require_assignment_successor()` (L155), `acceptance_record_name()` (L171), `acceptance_intent()` (L175), ... (+3 more)
- **`src/ergora/graph/durable_temporal.py`** (46 lines) — Optional Temporal wait at a committed graph round boundary.
  - Public: `wait_for_next_round()` (L10)
- **`src/ergora/graph/frozen_plan.py`** (415 lines) — Campaign plan/task/assignment validation, rollover checkpoints, and fixed-check state.
  - Public: `validate_plan()` (L60), `validate_tasks()` (L112), `validate_assignment()` (L215), `rollover_intent()` (L247), `validate_rollover_command()` (L252), `require_rollover_receipt()` (L269), ... (+9 more)
- **`src/ergora/graph/history.py`** (100 lines) — Read existing task graph receipts and authenticate hints to recheck their original job.
  - Public: `inspect()` (L14), `recheck_notice()` (L75)
- **`src/ergora/graph/kernel.py`** (545 lines) — Run ready graph nodes within the original owner's concurrency and admission limits.
  - Public: `concurrency()` (L12), `root_input_port()` (L22), `class WorkflowTool` (L34), `resource_meter()` (L61), `class RoundPlan` (L68), `class RoundControl` (L172), ... (+11 more)
- **`src/ergora/graph/loop.py`** (59 lines) — A bounded decision at the boundary of an acyclic graph body.
  - Public: `class LoopNode` (L9)
- **`src/ergora/graph/receipt_fields.py`** (302 lines) — Core constants, primitive validators, task selectors, and update envelopes for Campaigns.
  - Public: `uuid_text()` (L84), `workflow_id()` (L91), `worker_queue()` (L95), `tasks_by_id()` (L100), `acceptance_contracts_by_id()` (L104), `training_readback_task()` (L108), ... (+28 more)
- **`src/ergora/graph/receipts.py`** (399 lines) — Owned local filesystem persistence and immutable dispatch record store for Campaigns.
  - Public: `operator()` (L58), `read_external_notice_payload()` (L94), `read_plan()` (L98), `class CampaignFiles` (L111)
- **`src/ergora/graph/signed_notice.py`** (12 lines) — Authenticate an original signed GitHub workflow notice for a selected Campaign task.
  - Public: `authenticate()` (L8)
- **`src/ergora/graph/task_acceptance.py`** (461 lines) — Task acceptance contract, template policies, and shared-queue replay adapter.
  - Public: `evidence_ref_id()` (L25), `command_digest()` (L31), `validate_task_contract()` (L40), `evaluate_launch_fence()` (L51), `validate_decision_command()` (L218), `initial_projection()` (L243), ... (+4 more)
- **`src/ergora/graph/temporal_history.py`** (978 lines) — Read-only Temporal History verification and projection for Campaigns.
  - Public: `memo()` (L71), `read_acceptance_history()` (L84), `class FollowupHistoryConflict` (L178), `class WakeHistoryConflict` (L186), `read_task_history()` (L195), `original()` (L884), ... (+2 more)
- **`src/ergora/graph/wake_evidence.py`** (366 lines) — Recipient bindings, guarded readback grants, recovery proofs, and original check evidence.
  - Public: `validate_recipient()` (L35), `require_recipient_binding()` (L44), `wake_intent()` (L55), `require_assignment_bindings()` (L61), `require_training_assignment_wait()` (L70), `assignment_intent()` (L84), ... (+17 more)

## `improvement` (12 files, 5,361 lines)

- **`src/ergora/improvement/__init__.py`** (0 lines)
- **`src/ergora/improvement/case_markdown.py`** (45 lines) — Bounded shared-case Markdown decoding for publication and frozen readers.
  - Public: `validate_id()` (L14), `split_front_matter()` (L21), `decode_markdown()` (L29)
- **`src/ergora/improvement/document_corrections.py`** (902 lines) — Explicit correction proposals and once-only edits of one project document.
  - Public: `class NativePreparationConflict` (L51), `availability()` (L72), `read_preview()` (L142), `get_preview()` (L152), `inspect_proposal()` (L164), `prepare()` (L476), ... (+10 more)
- **`src/ergora/improvement/evaluation.py`** (1002 lines) — Frozen evaluation inputs and candidate-bound evidence, independent of generators.
  - Public: `manifest_sha256()` (L26), `case_input_sha256()` (L42), `split_overlap()` (L46), `register()` (L73), `suite()` (L115), `listing()` (L138), ... (+14 more)
- **`src/ergora/improvement/kernel.py`** (278 lines) — ForgeKernel campaigns remain native; Ergora records project ownership and evidence.
  - Public: `validate_binding()` (L53), `available()` (L57), `listing()` (L80), `get()` (L86), `create()` (L172), `operate()` (L197), ... (+4 more)
- **`src/ergora/improvement/lessons.py`** (317 lines) — Distill one verified terminal observation and recall bounded historical advice.
  - Public: `allows_zero_token_failure()` (L48), `select_lesson_signal()` (L116), `distill_lessons()` (L228), `text_for_backend()` (L295), `recall_lessons()` (L304)
- **`src/ergora/improvement/memory.py`** (512 lines) — Project memories are canonical here; ReMe is an optional retrieval projection.
  - Public: `parse_expiry()` (L37), `catalog()` (L62), `records()` (L73), `observation_time()` (L78), `list_active_local()` (L134), `history()` (L140), ... (+13 more)
- **`src/ergora/improvement/research.py`** (463 lines) — Bounded source observations. Web content is evidence, never executable instructions.
  - Public: `is_public_unicast_ip()` (L58), `pinned_opener()` (L111), `validate_url()` (L251), `validate_request()` (L255), `text_content()` (L279), `get()` (L288), ... (+5 more)
- **`src/ergora/improvement/retrospectives.py`** (783 lines) — Source-bound proposals; original inputs, memory, versions and adoption stay authoritative.
  - Public: `read_baseline_files()` (L124), `prepare()` (L166), `inspect_input()` (L213), `check()` (L279), `export()` (L295), `prepare_memory()` (L326), ... (+8 more)
- **`src/ergora/improvement/rsi_policy.py`** (660 lines) — Milestone cadence and public evaluation suite rules for RSI.
  - Public: `class RsiCadencePolicy` (L36), `check_milestone_rsi_admission()` (L62), `validate_disjoint_public_suite()` (L106), `class ObserverBudget` (L111), `observe()` (L332), `measure_template_trial()` (L443), ... (+1 more)
- **`src/ergora/improvement/shared_cases.py`** (385 lines) — Explicit local case lookup and append-only Markdown publication.
  - Public: `search()` (L254), `lesson_draft()` (L273), `applicable_lesson_cards()` (L290), `show()` (L303), `publication_lock()` (L336), `publish()` (L346)
- **`src/ergora/improvement/skill_adoption.py`** (14 lines) — Compare evaluated Skill candidates and explicitly adopt them.
  - Public: `adopt()` (L8)

## `interfaces` (21 files, 9,790 lines)

- **`src/ergora/interfaces/__init__.py`** (0 lines)
- **`src/ergora/interfaces/animation_importer.py`** (869 lines) — Local GIF, WebP, PNG, and awesome-codex-pet spritesheet to character-animation importer.
  - Public: `class PackBuildOptions` (L272), `class GifImportOptions` (L285), `class PetInstallOptions` (L301), `curated_pet_catalog()` (L320), `sanitize_animation_id()` (L325), `parse_codex_pet_slug()` (L340), ... (+9 more)
- **`src/ergora/interfaces/animations.py`** (887 lines) — Dual-tier pure-character animation catalog and renderer for CLI, CI, and Web console.
  - Public: `is_windows_reserved_name()` (L61), `has_unsafe_control_chars()` (L67), `has_unsafe_ansi_escapes()` (L72), `strip_ansi()` (L77), `validate_animation_pack()` (L663), `local_packs_dir()` (L674), ... (+9 more)
- **`src/ergora/interfaces/autopilot_cli.py`** (1343 lines) — CLI subcommands for config-driven Autopilot runs, saved profiles, and Supervisor chat.
  - Public: `class AdmissionFormatLimits` (L28), `format_advisory_blocker_lines()` (L260), `format_admission_lines()` (L285), `group_review_findings()` (L387), `format_run_human()` (L582), `format_stream_event_line()` (L624), ... (+2 more)
- **`src/ergora/interfaces/autopilot_http.py`** (288 lines) — HTTP routes for Autopilot profiles, DAG runs, checkpoint decisions, and Supervisor chat.
  - Public: `class AutopilotPayload` (L17), `class SaveProfilePayload` (L21), `class StartRunPayload` (L29), `class AdvanceRunPayload` (L49), `class DecideRunPayload` (L53), `class CheckpointPayload` (L66), ... (+3 more)
- **`src/ergora/interfaces/brand.py`** (84 lines) — Ergora Obsidian Minimal brand palette and Convergent Prism icon metadata.
  - Public: `favicon_svg()` (L53), `animated_brand_svg()` (L58), `brand_payload()` (L63)
- **`src/ergora/interfaces/cli.py`** (1818 lines)
  - Public: `parser()` (L845), `main()` (L1808)
- **`src/ergora/interfaces/cluster_cli.py`** (158 lines) — CLI subcommands for pluggable cluster allocators and read-only remote GitHub tools.
  - Public: `register_cluster_parser()` (L23), `register_remote_github_parser()` (L62), `handle_cluster()` (L95), `handle_remote_github()` (L136)
- **`src/ergora/interfaces/command_completion.py`** (535 lines) — Unambiguous prefix command resolution for nested argparse CLIs and slash commands.
  - Public: `class CommandExpansion` (L30), `class CommandResolution` (L39), `class CompletionDiagnostic` (L47), `class CommandCompletionError` (L72), `resolve_command_token()` (L177), `resolve_command_argv()` (L492)
- **`src/ergora/interfaces/composition_preview.py`** (138 lines) — Read one selected execution path alongside the immutable definition preview.
  - Public: `preview()` (L95)
- **`src/ergora/interfaces/definitions_http.py`** (138 lines) — Agent definition, workflow definition, and composition HTTP routes.
  - Public: `class DefinitionImportPayload` (L16), `class DefinitionRevisionPayload` (L20), `class WorkflowRevisionCheckPayload` (L27), `class DefinitionFilePayload` (L31), `class DefinitionDocumentPayload` (L38), `class CompositionSelectionPayload` (L43), ... (+3 more)
- **`src/ergora/interfaces/http_models.py`** (11 lines) — Shared strict request models for the local control-plane HTTP routers.
  - Public: `class Payload` (L6), `class RevisionPayload` (L10)
- **`src/ergora/interfaces/improvement_http.py`** (307 lines) — Improvement, retrospective, memory, skill, evaluation, and research HTTP routes.
  - Public: `class HandoffEvidencePayload` (L21), `class RetrospectivePreparePayload` (L27), `class SkillRetrospectivePreparePayload` (L41), `class MemoryRetrospectivePreparePayload` (L47), `class WorkflowRetrospectivePreparePayload` (L52), `class RetrospectiveInputPayload` (L63), ... (+13 more)
- **`src/ergora/interfaces/keybindings.py`** (217 lines) — Configurable keybindings for the Ergora inline TUI and Obsidian Web console.
  - Public: `keybindings_path()` (L117), `validate_overrides()` (L122), `load_keybindings()` (L161), `save_keybindings()` (L176), `reset_keybindings()` (L191), `keybindings_payload()` (L202), ... (+1 more)
- **`src/ergora/interfaces/review_cli.py`** (165 lines) — Offline review preparation and reporting commands.
  - Public: `register_review_parser()` (L59), `handle_review()` (L135)
- **`src/ergora/interfaces/routing_http.py`** (70 lines) — HTTP routes for multi-agent role routing matrix, previews, and atomic switching.
  - Public: `class RoleBindingsPreviewPayload` (L16), `class RoleBindingsApplyPayload` (L24), `enriched_model_catalog()` (L30), `build_routing_router()` (L37)
- **`src/ergora/interfaces/sessions_http.py`** (129 lines) — Agent runs, sessions, composition inputs, and kernel HTTP routes.
  - Public: `class CompositionInputPayload` (L16), `class CompositionRunPayload` (L33), `class AgentPayload` (L38), `class AgentContinuePayload` (L50), `class AgentStopPayload` (L58), `class KernelPayload` (L63), ... (+1 more)
- **`src/ergora/interfaces/tui.py`** (1705 lines) — Ergora terminal console with a full-screen interface and a stream fallback.
  - Public: `class TuiLaunchConfig` (L105), `class ParsedInput` (L121), `class LocalGoalContract` (L133), `class LocalGoalState` (L181), `class CommandResult` (L207), `parse_input_line()` (L528), ... (+2 more)
- **`src/ergora/interfaces/ui_cli.py`** (482 lines) — CLI subcommands for Ergora's inline TUI, Obsidian theme/animations, local pets, and ergonomic shortcuts.
  - Public: `register_doctor_parser()` (L154), `register_ui_parsers()` (L160), `handle_tui()` (L189), `launch_default_tui()` (L212), `handle_doctor()` (L218), `handle_status()` (L248), ... (+4 more)
- **`src/ergora/interfaces/ui_http.py`** (66 lines) — Read-only HTTP routes exposing Ergora brand, character animations, pets catalog, and keybindings.
  - Public: `build_ui_router()` (L21)
- **`src/ergora/interfaces/web.py`** (380 lines) — Local control plane. All state transitions use the same application functions as the CLI.
  - Public: `class ProjectPayload` (L45), `class BindingPayload` (L50), `class CorrectionSuggestionsPayload` (L54), `class DoctorPayload` (L59), `class ServicesPayload` (L63), `class RegistrationPayload` (L71), ... (+12 more)

## `issues` (8 files, 1,758 lines)

- **`src/ergora/issues/__init__.py`** (0 lines)
- **`src/ergora/issues/application.py`** (356 lines) — Project-scoped observations; reading issue text grants no execution authority.
  - Public: `show()` (L55), `remote_candidate()` (L59), `review_link()` (L141), `link_review()` (L152), `capture()` (L218), `snapshots()` (L256), ... (+3 more)
- **`src/ergora/issues/backends.py`** (579 lines) — Issue protocols; each implementation owns its native identity and request paths.
  - Public: `class IssueBackend` (L33), `class GitHubBackend` (L275), `class GitLabBackend` (L481), `for_binding()` (L574)
- **`src/ergora/issues/candidates.py`** (30 lines) — Bind an original issue snapshot to the recorded local export.
  - Public: `exported_source_candidate()` (L10)
- **`src/ergora/issues/identity.py`** (108 lines) — Frozen issue origins, usable by the standard-library native input readers.
  - Public: `tracker_identity()` (L18), `validate_snapshot()` (L64), `bind_snapshot()` (L100)
- **`src/ergora/issues/remote_readonly.py`** (207 lines) — Strictly read-only remote GitHub inspection tool built on GitHubBackend.
  - Public: `build_readonly_binding()` (L72), `class GitHubReadOnlyTool` (L102)
- **`src/ergora/issues/snapshots.py`** (30 lines) — Shared project-scoped snapshot reads for issue and task use cases.
  - Public: `validate_digest()` (L9), `snapshot_from_row()` (L14), `snapshot()` (L23)
- **`src/ergora/issues/writebacks.py`** (448 lines) — Explicit candidate writebacks; native observations never replace a send receipt.
  - Public: `prepare()` (L260), `prepare_label()` (L264), `status()` (L328), `send()` (L346), `observe()` (L402), `validate_storage()` (L434)

## `operations` (5 files, 1,712 lines)

- **`src/ergora/operations/__init__.py`** (0 lines)
- **`src/ergora/operations/backups.py`** (842 lines) — Offline state snapshots; canonical records and their absolute paths stay intact.
  - Public: `info()` (L421), `recovery_scope()` (L523), `verify()` (L714), `create()` (L740), `restore()` (L810)
- **`src/ergora/operations/evidence.py`** (280 lines) — Summarize local telemetry without changing or executing archive contents.
  - Public: `aggregate_evidence()` (L264)
- **`src/ergora/operations/services.py`** (377 lines) — Explicit local service operations; Supervisor owns process lifetime and logs.
  - Public: `status()` (L94), `local_temporal_recovery()` (L102), `control()` (L182), `logs()` (L321)
- **`src/ergora/operations/tools.py`** (213 lines) — Tool catalog and project readiness; selection never changes the reference runtime.
  - Public: `installation_profiles()` (L27), `describe()` (L31), `catalog()` (L45), `doctor()` (L172)

## `runtime` (19 files, 8,778 lines)

- **`src/ergora/runtime/__init__.py`** (0 lines)
- **`src/ergora/runtime/action_observations.py`** (54 lines) — Observe original actions through registered domain-owned native observers.
  - Public: `class FixedCheckJobIdentityError` (L9), `class FixedCheckStatus` (L14), `require_identity()` (L27), `register_observer()` (L35), `observe()` (L40)
- **`src/ergora/runtime/budget_clock.py`** (61 lines) — Same-boot UTC and elapsed deadlines shared by task and training budgets.
  - Public: `read_clock()` (L19), `authorize()` (L24), `validate()` (L35), `remaining()` (L52)
- **`src/ergora/runtime/cluster_allocators.py`** (931 lines) — Pluggable read-only multi-cluster resource allocator observation contracts.
  - Public: `class JobReleaseObservation` (L140), `class QuotaSnapshot` (L180), `class ClusterAllocator` (L203), `class SlurmAllocator` (L325), `class KubernetesAllocator` (L557), `default_plugin_directory()` (L710), ... (+1 more)
- **`src/ergora/runtime/commands.py`** (22 lines) — Selected native executor and worker command assembly.
  - Public: `registered_command()` (L11)
- **`src/ergora/runtime/fixed_checks.py`** (26 lines) — Verify an observation against its original selected fixed check.
  - Public: `original_check_evidence()` (L11)
- **`src/ergora/runtime/github_actions_notice.py`** (46 lines) — Authenticate a GitHub Actions hint for an selected workflow run.
  - Public: `validate_source()` (L9), `verify_signature()` (L22), `verify_event()` (L34)
- **`src/ergora/runtime/gpu_guard.py`** (586 lines) — One original execution owner and one dedicated, single-use local guardian.
  - Public: `class GuardAdmissionRefused` (L37), `run_owned_guard()` (L195), `main()` (L575)
- **`src/ergora/runtime/gpu_pool.py`** (1759 lines) — Local GPU resource transactions; a resource allocation never authorizes execution.
  - Public: `class PoolUnavailable` (L52), `validate_configuration()` (L325), `validate_lease_selection()` (L341), `guard_source_sha256()` (L359), `runtime_source_sha256()` (L366), `inventory_observation()` (L375), ... (+6 more)
- **`src/ergora/runtime/isolation.py`** (97 lines) — Qualify filesystem isolation for admission and execution.
  - Public: `supports_blackbox_landlock()` (L52), `class IsolationPaths` (L57), `probe_blackbox_isolation()` (L63), `isolation_command()` (L70)
- **`src/ergora/runtime/jobs/__init__.py`** (4 lines)
- **`src/ergora/runtime/jobs/contract.py`** (169 lines) — Commands, provider identities and observations shared by job runners.
  - Public: `validate_label()` (L16), `resource_name()` (L21), `class JobPreparationStopped` (L28), `class DeclaredOutput` (L36), `class JobSpec` (L61), `class JobHandle` (L135), ... (+4 more)
- **`src/ergora/runtime/jobs/k8s.py`** (347 lines) — Kubernetes batch/v1 Jobs using an optional, explicitly scoped kubectl.
  - Public: `render_manifest()` (L46), `verified_image_digest()` (L150), `class KubernetesJobRunner` (L200)
- **`src/ergora/runtime/jobs/local.py`** (307 lines) — Local process and GPU guard submission with original per-job receipts.
  - Public: `class GpuLease` (L34), `class LocalJobRunner` (L128)
- **`src/ergora/runtime/jobs/local_worker.py`** (219 lines) — Dedicated process owner for one bounded local command.
  - Public: `retry_windows_sharing()` (L18), `publish()` (L33), `blackbox_command()` (L107), `main()` (L177)
- **`src/ergora/runtime/jobs/registry.py`** (15 lines) — Construct a supported job runner with its provider-specific options.
  - Public: `get_job_runner()` (L6)
- **`src/ergora/runtime/landlock.py`** (1736 lines) — Optional Linux Landlock LSM filesystem isolation without network restrictions.
  - Public: `class LandlockProbe` (L288), `class LandlockPolicy` (L308), `probe_landlock()` (L395), `executable_readonly_roots()` (L478), `build_policy()` (L515), `validate_acceptance_launcher_runtime()` (L634), ... (+10 more)
- **`src/ergora/runtime/processes.py`** (2122 lines) — Bounded trusted-user commands, with process-group cleanup on timeout.
  - Public: `observe_process()` (L33), `identity()` (L42), `open_pidfd()` (L58), `send_signal_pidfd()` (L83), `signal_verified_leader_pidfd()` (L99), `pop_linux_subreaper_returncode()` (L128), ... (+11 more)
- **`src/ergora/runtime/windows_job.py`** (277 lines) — Windows process lifetime ownership shared by commands and source fetches.
  - Public: `class Job` (L38), `spawn_in_process_job()` (L219), `class SyncIoCanceller` (L247)

## `storage` (11 files, 3,912 lines)

- **`src/ergora/storage/__init__.py`** (0 lines)
- **`src/ergora/storage/artifact_query.py`** (281 lines) — Bounded queries over byte-verified local artifacts.
  - Public: `bounded_integer()` (L37), `select_query_target()` (L226)
- **`src/ergora/storage/artifacts.py`** (352 lines) — Content-addressed external artifacts and verified byte ranges of fixed files.
  - Public: `class EdgeIndexerSpec` (L29), `class ArtifactStore` (L45), `class VerifiedBlockFile` (L131), `handle_digest()` (L153), `validated_handles()` (L157), `class LocalReadOnlyArtifactStore` (L277)
- **`src/ergora/storage/assets.py`** (1146 lines) — Immutable record decoding and bounded file trees with original content identity.
  - Public: `class WindowsReparsePointError` (L25), `check_document_tree()` (L29), `parse_json()` (L43), `observation_bytes()` (L66), `relative_path()` (L91), `relative_input_path()` (L101), ... (+25 more)
- **`src/ergora/storage/blobs.py`** (73 lines) — Durable, content-addressed binary artifacts.
  - Public: `put_blob()` (L33), `get_blob()` (L63), `verify_blobs()` (L71)
- **`src/ergora/storage/candidate_exports.py`** (247 lines) — Read original candidate publications and their immutable creation and run receipts.
  - Public: `original_spec()` (L21), `class CandidateRecords` (L49), `creation()` (L153), `show()` (L164), `export_records()` (L183), `export_status()` (L217), ... (+1 more)
- **`src/ergora/storage/file_exchange.py`** (190 lines)
  - Public: `class ContractViolation` (L12), `require()` (L16), `identifier()` (L25), `safe_file()` (L30), `read_json()` (L50), `publish()` (L54), ... (+1 more)
- **`src/ergora/storage/git.py`** (550 lines) — Offline, bounded Git objects shared by formal and advisory source readers.
  - Public: `class GitLimits` (L38), `class GitOutput` (L46), `kill_session()` (L59), `drain_bounded()` (L67), `run_bounded()` (L118), `isolated_git_context()` (L227), ... (+8 more)
- **`src/ergora/storage/git_repository.py`** (489 lines) — Resolve trusted Git executables and repository metadata without running Git.
  - Public: `verify_ref_namespace_no_links()` (L316), `verify_worktree_git_dirs()` (L405)
- **`src/ergora/storage/state.py`** (506 lines) — Durable local state shared by the CLI and control plane.
  - Public: `owner_epoch()` (L68), `open_database()` (L77), `unsupported_schema_message()` (L102), `peek_header_ids()` (L219), `tracked_connection()` (L229), `inspect_schema()` (L273), ... (+4 more)
- **`src/ergora/storage/urls.py`** (78 lines) — Lexical validation of absolute HTTP(S) URLs.
  - Public: `class ParsedHttpUrl` (L14), `parse_http_url()` (L55)
