// Autopilot Dashboard, Pending Checkpoint Decision Cards, and Bilingual Template Supervisor Chat.
// All dynamic server data enters the DOM strictly as plain text nodes via ui.js helpers.
import { api } from "./api.js";
import { app } from "./state.js";
import { openDrawer } from "./studio.js";
import {
  node,
  button,
  pre,
  heading,
  panel,
  empty,
  row,
  badge,
  table,
  notify,
  short,
} from "./ui.js";

const TERMINAL_STATUSES = new Set(["completed", "aborted", "stopped", "expired", "failed"]);
const NON_EDITABLE_STATUSES = new Set([...TERMINAL_STATUSES, "stopping", "needs_reconciliation", "waiting_external"]);
const RUN_STATUS_FILTERS = [
  ["", "全部状态 / All"],
  ["running", "running · 运行中"],
  ["waiting_external", "waiting_external · 等待外部作业"],
  ["awaiting_decision", "awaiting_decision · 待决策"],
  ["awaiting_acceptance", "awaiting_acceptance · 待验收"],
  ["completed", "completed · 已完成"],
  ["stopped", "stopped · 已停止"],
  ["aborted", "aborted · 已中止"],
  ["expired", "expired · 已过期"],
  ["failed", "failed · 失败"],
  ["needs_reconciliation", "needs_reconciliation · 待对账"],
];
const QUICK_SUPERVISOR_CHIPS = ["profiles", "status", "需要我决策", "help"];

const viewState = {
  scopeDir: null,
  profiles: [],
  runs: [],
  sessions: [],
  selectedRunId: null,
  selectedRun: null,
  selectedTrajectoryRunId: null,
  selectedTrajectoryFence: "",
  selectedTrajectory: null,
  selectedSessionId: null,
  selectedSession: null,
  suggestedActions: [],
  filterProject: "",
  filterStatus: "",
  launchMode: "inline",
  launchProfile: "",
  launchFormat: "yaml",
  launchProfileName: "",
  launchContent: "",
  launchGoal: "",
  launchHumanGates: "",
  launchAutoAdvance: false,
  decisionNote: "",
  stopReason: "",
  cpNode: "",
  cpMode: "human",
  cpWhen: "before",
  chatInput: "",
  bindSelectedRun: true,
  errorBanner: "",
  loading: false,
  busy: false,
  activeContainer: null,
  reloadSeq: 0,
  runSeq: 0,
  trajectorySeq: 0,
  sessionSeq: 0,
};

function runFenceKey(run) {
  if (!run || typeof run !== "object") return "";
  return `${run.run_id || ""}:${run.fencing_epoch ?? ""}:${run.status || ""}:${run.updated_at || ""}`;
}

function invalidateTrajectory() {
  viewState.trajectorySeq += 1;
  viewState.selectedTrajectoryRunId = null;
  viewState.selectedTrajectoryFence = "";
  viewState.selectedTrajectory = null;
}

function setSelectedRun(run) {
  const prevFence = runFenceKey(viewState.selectedRun);
  const nextFence = runFenceKey(run);
  viewState.selectedRun = run;
  if (prevFence !== nextFence) {
    invalidateTrajectory();
  }
}

export function autopilotStatusTone(value) {
  if (["completed", "approved", "approve", "succeeded"].includes(value)) return "green";
  if (
    [
      "awaiting_decision",
      "awaiting_acceptance",
      "running",
      "waiting_external",
      "stopping",
      "dispatched",
      "pending",
    ].includes(value)
  )
    return "amber";
  if (
    [
      "failed",
      "aborted",
      "expired",
      "needs_reconciliation",
      "cancelled",
      "request-changes",
    ].includes(value)
  )
    return "red";
  return "gray";
}

export function parseGateList(text) {
  if (typeof text !== "string") return [];
  const seen = new Set();
  const gates = [];
  for (const raw of text.split(/[\n,]+/)) {
    const cleaned = raw.trim();
    if (cleaned && !seen.has(cleaned)) {
      seen.add(cleaned);
      gates.push(cleaned);
    }
  }
  return gates;
}

export function buildStarterYaml(projectId) {
  const project = projectId || "demo-project";
  return [
    `project: ${project}`,
    "workflow: training-optimization-loop",
    "# Before launch, set workspace_dir to the absolute path of a Git worktree this run may modify.",
    "# workspace_dir: /path/to/worktree",
    "goal: Inspect baseline and propose bounded improvements",
    "human_gates:",
    "  - final_accept",
    "",
  ].join("\n");
}

export function formatBudgetSummary(run) {
  const budget = run?.config?.budget || {};
  const elapsed =
    typeof run?.execution_elapsed_seconds === "number"
      ? `${run.execution_elapsed_seconds.toFixed(1)}s`
      : "0.0s";
  const wall = budget.wall_seconds !== undefined ? `${budget.wall_seconds}s` : "—";
  const leaf = budget.leaf_timeout_seconds !== undefined ? `${budget.leaf_timeout_seconds}s` : "—";
  const ttl =
    budget.checkpoint_ttl_seconds !== null && budget.checkpoint_ttl_seconds !== undefined
      ? ` · TTL ${budget.checkpoint_ttl_seconds}s`
      : "";
  return `${elapsed} / ${wall} · Leaf ${leaf}${ttl}`;
}

export function effectiveCheckpointForLeaf(run, leafPath) {
  const specific = run?.checkpoints?.[leafPath];
  if (specific && typeof specific === "object") return specific;
  return { mode: run?.config?.default_gate || "auto", when: "before" };
}

export function admissionDiagnosticTone(severity) {
  const level = typeof severity === "string" ? severity.trim().toLowerCase() : "";
  if (["error", "critical", "fatal"].includes(level)) return "red";
  if (["warning", "warn"].includes(level)) return "amber";
  if (["ok", "passed", "success"].includes(level)) return "green";
  return "gray";
}

function cleanText(value) {
  return typeof value === "string" ? value.trim() : "";
}

function renderAdmissionMaterials(context) {
  if (!context) return null;
  const hasTaskText = typeof context.task_text_provided === "boolean";
  const hasTaskFile = Object.prototype.hasOwnProperty.call(context, "task_file");
  const hasContextFiles = Object.prototype.hasOwnProperty.call(context, "context_files");
  if (!hasTaskText && !hasTaskFile && !hasContextFiles) return null;

  const taskFile = cleanText(context.task_file);
  const contextFiles = Array.isArray(context.context_files)
    ? context.context_files.map((item) => cleanText(item)).filter(Boolean)
    : [];

  const chips = [
    hasTaskText
      ? badge(
          `task_text: ${context.task_text_provided ? "yes" : "no"}`,
          context.task_text_provided ? "green" : "gray",
        )
      : null,
    hasTaskFile ? badge(taskFile ? "task_file: attached" : "task_file: none", "gray") : null,
    hasContextFiles
      ? badge(`context_files: ${contextFiles.length ? contextFiles.length : "none"}`, "gray")
      : null,
  ].filter(Boolean);

  const maxListedFiles = 24;
  const shownFiles = contextFiles.slice(0, maxListedFiles);
  const extraFiles = contextFiles.length - shownFiles.length;
  const detailLines = [];
  if (taskFile) {
    detailLines.push(`task_file: ${taskFile}`);
  }
  if (shownFiles.length) {
    const fileList = extraFiles > 0 ? `${shownFiles.join(", ")}, +${extraFiles} more` : shownFiles.join(", ");
    detailLines.push(`context_files: ${fileList}`);
  }

  return node(
    "div",
    { className: "autopilot-admission-materials", "data-autopilot-admission-materials": "1" },
    chips.length ? node("div", { className: "autopilot-inline-badges" }, ...chips) : null,
    ...detailLines.map((line) => node("div", { className: "autopilot-meta mono" }, line)),
  );
}

function renderAdmissionEvidence(context) {
  if (!context || !Array.isArray(context.evidence_files)) return null;
  const items = context.evidence_files
    .filter((item) => item && typeof item === "object" && !Array.isArray(item))
    .map((item) => ({
      name: cleanText(item.name),
      size:
        typeof item.size === "number" && Number.isInteger(item.size) && item.size >= 0
          ? item.size
          : null,
      sha256: cleanText(item.sha256),
    }))
    .filter((item) => item.name || item.size !== null || item.sha256);
  if (!items.length) return null;

  const maxListedEvidence = 24;
  const shown = items.slice(0, maxListedEvidence);
  const extra = items.length - shown.length;
  return node(
    "div",
    { className: "autopilot-admission-materials", "data-autopilot-admission-evidence": "1" },
    node(
      "div",
      { className: "autopilot-inline-badges" },
      badge(`evidence_files: ${items.length}`, "gray"),
    ),
    ...shown.map((item) => {
      const meta = [];
      if (item.size !== null) meta.push(`${item.size} B`);
      if (item.sha256) meta.push(`sha256=${short(item.sha256)}`);
      const label = meta.length ? `${item.name || "—"} (${meta.join(", ")})` : item.name || "—";
      return node("div", { className: "autopilot-meta mono" }, label);
    }),
    extra > 0 ? node("div", { className: "autopilot-meta mono" }, `… +${extra} more evidence files`) : null,
  );
}

function renderAdmissionCoverage(admission) {
  const coverage = admission?.coverage;
  if (!coverage || typeof coverage !== "object" || Array.isArray(coverage)) return null;
  const status = cleanText(coverage.coverage_status) || cleanText(coverage.kind);
  if (!status) return null;
  return node(
    "div",
    { className: "autopilot-admission-materials", "data-autopilot-admission-coverage": "1" },
    badge(`coverage: ${status}`, "gray"),
  );
}

function renderAdmissionSourceExcerpts(context) {
  if (!context || !Array.isArray(context.source_excerpts)) return null;
  const items = context.source_excerpts
    .filter((item) => item && typeof item === "object" && !Array.isArray(item) && cleanText(item.path))
    .slice(0, 24);
  if (!items.length) return null;
  return node(
    "div",
    { className: "autopilot-admission-materials", "data-autopilot-admission-source-excerpts": "1" },
    node("div", { className: "autopilot-inline-badges" }, badge(`source_excerpts: ${items.length}`, "gray")),
    ...items.map((item) => {
      const pathText = cleanText(item.path);
      const span =
        Number.isInteger(item.start_line) && Number.isInteger(item.end_line)
          ? ` L${item.start_line}-L${item.end_line}`
          : "";
      const meta = [];
      const commit = cleanText(item.source_commit);
      if (commit) meta.push(`commit=${short(commit)}`);
      const sha = cleanText(item.file_sha256);
      if (sha) meta.push(`sha256=${short(sha)}`);
      return node("div", { className: "autopilot-meta mono" }, `${pathText}${span}${meta.length ? ` (${meta.join(", ")})` : ""}`);
    }),
  );
}

function renderAdmissionFlowMapRequirements(admission) {
  if (!Array.isArray(admission?.flow_map_requirements)) return null;
  const items = admission.flow_map_requirements.filter(
    (item) => item && typeof item === "object" && !Array.isArray(item) && (cleanText(item.leaf) || cleanText(item.short_leaf)),
  );
  if (!items.length) return null;
  return node(
    "div",
    { className: "autopilot-admission-materials", "data-autopilot-admission-flow-map": "1" },
    node("div", { className: "autopilot-inline-badges" }, badge(`flow_map_requirements: ${items.length}`, "gray")),
    ...items.map((item) => {
      const leaf = cleanText(item.short_leaf) || cleanText(item.leaf);
      const port = cleanText(item.port) || "flow";
      const producer = cleanText(item.producer) || "none";
      const satisfied = item.satisfied === true && item.compatible !== false;
      const status = cleanText(item.status) || (satisfied ? "satisfied" : "incompatible");
      const reason = cleanText(item.reason);
      const badgeLabel = reason && !satisfied ? `${status}: ${reason}` : status;
      return node(
        "div",
        { className: "autopilot-inline-badges" },
        badge(badgeLabel, satisfied ? "green" : "red"),
        node("span", { className: "autopilot-meta mono" }, `${leaf} port=${port} producer=${producer}`),
      );
    }),
  );
}

function renderAdmissionEvidenceTrust(admission) {
  const trust = admission?.evidence_trust;
  if (!trust || typeof trust !== "object" || Array.isArray(trust)) return null;
  const level = cleanText(trust.evidence_trust_level);
  if (!level) return null;
  const stage = cleanText(trust.review_stage);
  const status = cleanText(trust.measured_adoption_status);
  const eligible = trust.measured_adoption_eligible === true;
  const tone = eligible ? "green" : level === "operator_attestation" ? "amber" : "red";
  return node(
    "div",
    { className: "autopilot-admission-materials", "data-autopilot-admission-evidence-trust": "1" },
    node(
      "div",
      { className: "autopilot-inline-badges" },
      stage ? badge(`stage: ${stage}`, "gray") : null,
      badge(`evidence_trust: ${level}`, tone),
      badge(`measured_adoption_eligible: ${eligible ? "yes" : "no"}`, eligible ? "green" : "amber"),
      status ? badge(`status: ${status}`, "gray") : null,
    ),
  );
}

export function renderSearchPathSection(run, trajectory = null) {
  const sp =
    trajectory && typeof trajectory === "object" && trajectory.search_path && typeof trajectory.search_path === "object"
      ? trajectory.search_path
      : run?.search_path;
  if (!sp || typeof sp !== "object" || Array.isArray(sp)) return null;
  const lineage = sp.lineage && typeof sp.lineage === "object" ? sp.lineage : {};
  const rve = sp.retry_vs_exploration && typeof sp.retry_vs_exploration === "object" ? sp.retry_vs_exploration : {};
  const debits = sp.debits && typeof sp.debits === "object" ? sp.debits : {};
  const waits = sp.waits && typeof sp.waits === "object" ? sp.waits : {};
  const outcomes = sp.outcomes && typeof sp.outcomes === "object" ? sp.outcomes : {};
  const surf = sp.surface_coverage && typeof sp.surface_coverage === "object" ? sp.surface_coverage : {};
  const miss = surf.missingness && typeof surf.missingness === "object" ? surf.missingness : {};
  const rejected = Array.isArray(sp.rejected_candidates) ? sp.rejected_candidates : [];
  const failedAttempts = Array.isArray(sp.failed_attempts) ? sp.failed_attempts : [];
  const alternatives = Array.isArray(sp.alternatives) ? sp.alternatives : [];
  const openAttempts = Array.isArray(sp.open_attempts) ? sp.open_attempts : [];
  const openWaits = Array.isArray(waits.open_external_operations) ? waits.open_external_operations : [];
  const waitsUnavailable = waits.status && waits.status !== "available";
  const openWaitsTotal =
    typeof waits.open_external_operations_total === "number"
      ? waits.open_external_operations_total
      : openWaits.length;
  const landing = outcomes.landing && typeof outcomes.landing === "object" ? outcomes.landing : {};
  const landedLabel =
    landing.landed === true ? "yes" : landing.landed === false ? "no" : "unknown";
  const landedTone = landing.landed === true ? "green" : landing.landed === false ? "amber" : "gray";
  const missReasons = Array.isArray(miss.reasons) ? miss.reasons.filter((item) => typeof item === "string" && item) : [];
  const hasMissing = Boolean(
    miss.has_missing_data ||
      Number(surf.nodes?.compaction_unknown_nodes || 0) > 0 ||
      Number(surf.nodes?.compaction_unknown_attempts || 0) > 0 ||
      waitsUnavailable,
  );
  const sprint = debits.sprint_budget && typeof debits.sprint_budget === "object" ? debits.sprint_budget : null;

  const summaryBadges = [
    badge(`exploration: ${Number(rve.exploration || 0)}`, "gray"),
    badge(`retries: ${Number(rve.retries || 0)}`, Number(rve.retries || 0) > 0 ? "amber" : "gray"),
    badge(`rejected: ${rejected.length}`, rejected.length > 0 ? "amber" : "gray"),
    failedAttempts.length > 0 ? badge(`failed_attempts: ${failedAttempts.length}`, "red") : null,
    badge(`open_attempts: ${openAttempts.length}`, openAttempts.length > 0 ? "amber" : "gray"),
    waitsUnavailable
      ? badge("open_waits: unavailable", "amber")
      : badge(`open_waits: ${openWaitsTotal}`, openWaitsTotal > 0 ? "amber" : "gray"),
    debits.shot_limit !== null && debits.shot_limit !== undefined
      ? badge(`shots: ${Number(debits.shots_spent || 0)}/${debits.shot_limit}`, "gray")
      : null,
    sprint && sprint.active_limit_seconds !== null && sprint.active_limit_seconds !== undefined
      ? badge(`sprint_left: ${sprint.active_remaining_seconds}s/${sprint.active_limit_seconds}s`, "gray")
      : null,
    lineage.parent_round !== null && lineage.parent_round !== undefined
      ? badge(`parent_round: ${lineage.parent_round}`, "gray")
      : null,
    cleanText(lineage.parent_attempt) ? badge(`parent_attempt: ${short(lineage.parent_attempt)}`, "gray") : null,
    cleanText(outcomes.review_outcome)
      ? badge(`review: ${cleanText(outcomes.review_outcome)}`, autopilotStatusTone(outcomes.review_outcome))
      : null,
    badge(`landed: ${landedLabel}`, landedTone),
    badge(
      hasMissing
        ? `telemetry: partial${missReasons.length ? ` (${missReasons.join(",")})` : ""}`
        : "telemetry: complete",
      hasMissing ? "amber" : "green",
    ),
  ].filter(Boolean);

  const surfaceMeta = [
    `skills=${Number(surf.skills?.count || 0)}`,
    `nodes=${Number(surf.nodes?.count || 0)}`,
    `knowledge=${Number(surf.knowledge?.count || 0)}`,
    `tools=${Number(surf.tools?.count || 0)}`,
    `prompt_sections=${Number(surf.prompt_sections?.count || 0)}`,
    `missing_sidecars=${Number(miss.sidecar_missing_attempts || 0)}`,
  ].join(" · ");

  const rejectedTable = rejected.length
    ? table(
        ["轮次 / Round", "候选 / Candidate", "结论 / Disposition", "原因 / Reason"],
        rejected.slice(0, 12).map((item) => [
          item.round !== null && item.round !== undefined ? String(item.round) : "—",
          cleanText(item.candidate) || "—",
          cleanText(item.disposition) || "—",
          cleanText(item.reason) || "—",
        ]),
      )
    : null;

  const alternativesTable = alternatives.length
    ? table(
        ["来源 / Source", "轮次 / Round", "项 / Label", "说明 / Reason"],
        alternatives.slice(0, 12).map((item) => [
          cleanText(item.source) || "—",
          item.round !== null && item.round !== undefined ? String(item.round) : "—",
          cleanText(item.label) || "—",
          cleanText(item.reason) || "—",
        ]),
      )
    : null;

  return node(
    "div",
    { className: "autopilot-admission-card", "data-autopilot-search-path": "1" },
    node(
      "div",
      { className: "autopilot-card-head" },
      node("strong", {}, "探索路径轨迹 / Search-Path Trajectory"),
      node("div", { className: "autopilot-inline-badges" }, badge("execution_authorized: false", "gray")),
    ),
    node("div", { className: "autopilot-inline-badges" }, ...summaryBadges),
    node("div", { className: "autopilot-meta mono" }, surfaceMeta),
    rejectedTable,
    alternativesTable,
  );
}

export function renderAdvisoryBlockersSection(run) {
  const raw = run?.advisory_blocker_handoffs;
  if (!Array.isArray(raw)) return null;
  const items = raw.filter(
    (item) => item && typeof item === "object" && !Array.isArray(item) && cleanText(item.blocker),
  );
  if (!items.length) return null;
  return node(
    "div",
    { className: "autopilot-admission-card", "data-autopilot-advisory-blockers": "1" },
    node(
      "div",
      { className: "autopilot-card-head" },
      node("strong", {}, `只读阻塞建议投影 / Advisory Blocker Handoffs (${items.length})`),
      node("div", { className: "autopilot-inline-badges" }, badge("authority_effect: none", "gray")),
    ),
    table(
      ["来源叶 / Producer", "轮次 / Round", "阻塞 / Blocker", "建议方向 / Direction", "证据引用 / Ref"],
      items.slice(0, 16).map((item) => [
        node("span", { className: "mono" }, cleanText(item.producer_leaf) || "—"),
        badge(
          `${cleanText(item.source) || "current_round"} · r${item.round ?? "?"} a${item.attempt ?? "?"}`,
          "gray",
        ),
        node("span", {}, cleanText(item.blocker)),
        node("span", {}, cleanText(item.suggested_direction) || "—"),
        node("span", { className: "mono" }, cleanText(item.evidence_ref) || "—"),
      ]),
    ),
  );
}

export function renderAdmissionSection(run) {
  const admission = run?.admission;
  if (!admission || typeof admission !== "object" || Array.isArray(admission)) {
    return null;
  }
  const mode = cleanText(admission.mode);
  const context =
    admission.context && typeof admission.context === "object" && !Array.isArray(admission.context)
      ? admission.context
      : null;
  const access = context ? cleanText(context.access) : "";
  const hasRoutesArray = Array.isArray(admission.routes);
  const routes = hasRoutesArray
    ? admission.routes.filter((item) => item && typeof item === "object" && !Array.isArray(item))
    : [];
  const diagnostics = Array.isArray(admission.diagnostics)
    ? admission.diagnostics.filter((item) => item && typeof item === "object" && !Array.isArray(item))
    : [];

  const headerBadges = [
    mode ? badge(`mode: ${mode}`, "gray") : null,
    access ? badge(`access: ${access}`, "gray") : null,
  ].filter(Boolean);

  const materialsNode = renderAdmissionMaterials(context);
  const coverageNode = renderAdmissionCoverage(admission);
  const excerptsNode = renderAdmissionSourceExcerpts(context);
  const evidenceNode = renderAdmissionEvidence(context);
  const flowMapNode = renderAdmissionFlowMapRequirements(admission);
  const evidenceTrustNode = renderAdmissionEvidenceTrust(admission);

  const routesNode = routes.length
    ? node(
        "div",
        { "data-autopilot-admission-routes": "1" },
        table(
          ["节点 / Leaf", "工具与模型 / Tool & Model", "模式 / Mode", "来源 / Source"],
          routes.map((route) => {
            const pathText = cleanText(route.path) || "—";
            const toolText = cleanText(route.tool) || "—";
            const modelText = cleanText(route.model);
            const modeText = cleanText(route.mode) || "—";
            const sourceText = cleanText(route.source) || "—";
            return [
              node("span", { className: "mono" }, pathText),
              node("span", { className: "mono" }, modelText ? `${toolText} / ${modelText}` : toolText),
              badge(modeText, "gray"),
              node("span", { className: "autopilot-meta mono" }, sourceText),
            ];
          }),
        ),
      )
    : hasRoutesArray
      ? node("div", { className: "autopilot-meta", "data-autopilot-admission-routes": "0" }, "无可运行叶路由 / No runnable leaf routes")
      : null;

  const diagnosticsNode = diagnostics.length
    ? node(
        "div",
        { className: "autopilot-admission-diagnostics", "data-autopilot-admission-diagnostics": "1" },
        ...diagnostics.map((diag) => {
          const severity = (cleanText(diag.severity) || "info").toLowerCase();
          const code = cleanText(diag.code) || "diagnostic";
          const message = cleanText(diag.message);
          const remediation = cleanText(diag.remediation);
          const tone = admissionDiagnosticTone(severity);
          return node(
            "div",
            {
              className: `autopilot-diagnostic-item tone-${tone}`,
              "data-autopilot-diagnostic": code,
              "data-severity": severity,
            },
            node(
              "div",
              { className: "autopilot-inline-badges" },
              badge(severity, tone),
              node("code", { className: "mono" }, code),
            ),
            message ? node("div", { className: "autopilot-diagnostic-message" }, message) : null,
            remediation
              ? node("div", { className: "autopilot-meta" }, `建议处理 / Remediation: ${remediation}`)
              : null,
          );
        }),
      )
    : null;

  if (
    !headerBadges.length &&
    !materialsNode &&
    !coverageNode &&
    !excerptsNode &&
    !evidenceNode &&
    !flowMapNode &&
    !evidenceTrustNode &&
    !diagnosticsNode &&
    !routesNode
  ) {
    return null;
  }

  return node(
    "div",
    { className: "autopilot-admission-card", "data-autopilot-admission": "1" },
    node(
      "div",
      { className: "autopilot-card-head" },
      node("strong", {}, "准入与路由回执 / Admission"),
      headerBadges.length ? node("div", { className: "autopilot-inline-badges" }, ...headerBadges) : null,
    ),
    materialsNode,
    coverageNode,
    excerptsNode,
    evidenceNode,
    flowMapNode,
    evidenceTrustNode,
    diagnosticsNode,
    routesNode,
  );
}

function resetScopeIfNeeded() {
  const scope = app.bootstrap?.state_directory || "";
  if (viewState.scopeDir !== scope) {
    viewState.scopeDir = scope;
    viewState.profiles = [];
    viewState.runs = [];
    viewState.sessions = [];
    viewState.selectedRunId = null;
    setSelectedRun(null);
    viewState.selectedSessionId = null;
    viewState.selectedSession = null;
    viewState.suggestedActions = [];
    viewState.filterProject = app.project || "";
    viewState.filterStatus = "";
    viewState.launchProfile = "";
    viewState.launchContent = buildStarterYaml(app.project);
    viewState.launchProfileName = "";
    viewState.launchGoal = "";
    viewState.launchHumanGates = "";
    viewState.launchAutoAdvance = false;
    viewState.decisionNote = "";
    viewState.stopReason = "";
    viewState.chatInput = "";
    viewState.errorBanner = "";
    viewState.loading = false;
    viewState.busy = false;
    viewState.activeContainer = null;
  } else if (!viewState.launchContent) {
    viewState.launchContent = buildStarterYaml(app.project);
  }
}

function isMountActive(container, expectedScope) {
  return Boolean(container.isConnected) && (app.bootstrap?.state_directory || "") === expectedScope;
}

function statusBadge(value) {
  return badge(String(value || "unknown"), autopilotStatusTone(value));
}

function reviewBadge(run, compact = false) {
  switch (run.review_outcome) {
    case "completed_unapproved": {
      const manual = run.acceptance_source === "human_final_accept" ? " (manual acceptance)" : "";
      return badge(compact ? "UNAPPROVED" : "审查未通过 / reviews NOT approved" + manual, "amber");
    }
    case "contract_gap":
      return badge(compact ? "CONTRACT GAP" : "审查回复不完整 / Review contract gap", "amber");
    case "changes_requested":
      return badge(compact ? "CHANGES" : "要求修改 / Changes requested", "amber");
    case "all_approved":
      return badge(compact ? "APPROVED" : "必需审查已通过 / Required reviews approved", "green");
    case "advisory_only":
      return badge(compact ? "ADVISORY" : "仅建议 / Advisory reviews only", "gray");
    case "no_reviewers":
      return badge(compact ? "NO REVIEWS" : "无审查者 / No reviewers", "gray");
    default:
      return null;
  }
}

function syncCheckpointDefaults(run) {
  if (!run) return;
  const targets = [...(run.leaves || []).map((leaf) => leaf.short_path), "final_accept"];
  if (!targets.includes(viewState.cpNode)) {
    viewState.cpNode = targets[0] || "final_accept";
  }
  if (viewState.cpNode === "final_accept") {
    viewState.cpWhen = "after";
  }
}

async function fetchRunDetail(runId) {
  if (!runId) return null;
  return api(`/api/autopilot/runs/${encodeURIComponent(runId)}`);
}

async function fetchSessionDetail(sessionId) {
  if (!sessionId) return null;
  return api(`/api/autopilot/sessions/${encodeURIComponent(sessionId)}`);
}

async function runMutation(container, expectedScope, action) {
  if (viewState.busy) return undefined;
  viewState.busy = true;
  renderContainer(container, expectedScope);
  try {
    return await action();
  } finally {
    viewState.busy = false;
    const target = isMountActive(container, expectedScope)
      ? container
      : viewState.activeContainer;
    if (target && isMountActive(target, expectedScope)) {
      renderContainer(target, expectedScope);
    }
  }
}

async function reloadAll(container, expectedScope, { preserveRun = true, preserveSession = true } = {}) {
  const seq = ++viewState.reloadSeq;
  viewState.loading = true;
  viewState.errorBanner = "";
  renderContainer(container, expectedScope);
  try {
    const runParams = new URLSearchParams();
    if (viewState.filterProject) runParams.set("project", viewState.filterProject);
    if (viewState.filterStatus) runParams.set("status", viewState.filterStatus);
    const runUrl = runParams.toString() ? `/api/autopilot/runs?${runParams}` : "/api/autopilot/runs";

    const [profileRes, runsRes, sessionsRes] = await Promise.all([
      api("/api/autopilot/profiles"),
      api(runUrl),
      api("/api/autopilot/sessions"),
    ]);
    if (!isMountActive(container, expectedScope) || seq !== viewState.reloadSeq) return;

    viewState.profiles = Array.isArray(profileRes?.profiles) ? profileRes.profiles : [];
    viewState.runs = Array.isArray(runsRes?.runs) ? runsRes.runs : [];
    viewState.sessions = Array.isArray(sessionsRes?.sessions) ? sessionsRes.sessions : [];

    if (!viewState.profiles.length) {
      viewState.launchProfile = "";
    } else if (!viewState.profiles.some((p) => p.name === viewState.launchProfile)) {
      viewState.launchProfile = viewState.profiles[0].name;
    }

    const wantedRunId = preserveRun ? viewState.selectedRunId : null;
    const matchedRun =
      wantedRunId && viewState.runs.some((r) => r.run_id === wantedRunId)
        ? wantedRunId
        : viewState.runs[0]?.run_id || null;
    viewState.selectedRunId = matchedRun;

    const wantedSessionId = preserveSession ? viewState.selectedSessionId : null;
    const matchedSession =
      wantedSessionId && viewState.sessions.some((s) => s.session_id === wantedSessionId)
        ? wantedSessionId
        : viewState.sessions[0]?.session_id || null;
    viewState.selectedSessionId = matchedSession;

    const runFetchSeq = ++viewState.runSeq;
    const sessionFetchSeq = ++viewState.sessionSeq;

    const [runOutcome, sessionOutcome] = await Promise.allSettled([
      matchedRun ? fetchRunDetail(matchedRun) : Promise.resolve(null),
      matchedSession ? fetchSessionDetail(matchedSession) : Promise.resolve(null),
    ]);
    if (!isMountActive(container, expectedScope)) return;

    const detailErrors = [];
    if (runFetchSeq === viewState.runSeq && viewState.selectedRunId === matchedRun) {
      if (runOutcome.status === "fulfilled") {
        setSelectedRun(runOutcome.value);
        syncCheckpointDefaults(runOutcome.value);
      } else {
        setSelectedRun(null);
        detailErrors.push(runOutcome.reason?.message || "无法读取运行详情");
      }
    }
    if (sessionFetchSeq === viewState.sessionSeq && viewState.selectedSessionId === matchedSession) {
      if (sessionOutcome.status === "fulfilled") {
        viewState.selectedSession = sessionOutcome.value;
      } else {
        viewState.selectedSession = null;
        detailErrors.push(sessionOutcome.reason?.message || "无法读取监管者会话");
      }
    }
    if (seq === viewState.reloadSeq) {
      viewState.loading = false;
      if (detailErrors.length && !viewState.errorBanner) {
        viewState.errorBanner = detailErrors.join(" · ");
      }
    }
    renderContainer(container, expectedScope);
  } catch (error) {
    if (!isMountActive(container, expectedScope) || seq !== viewState.reloadSeq) return;
    viewState.loading = false;
    viewState.errorBanner = error.message || "无法读取 Autopilot 状态";
    renderContainer(container, expectedScope);
  }
}

async function selectRun(container, expectedScope, runId, { preserveDraft = false } = {}) {
  const seq = ++viewState.runSeq;
  const previousRunId = viewState.selectedRunId;
  viewState.selectedRunId = runId;
  if (previousRunId !== runId) {
    invalidateTrajectory();
  }
  viewState.errorBanner = "";
  renderContainer(container, expectedScope);
  try {
    const detail = await fetchRunDetail(runId);
    if (!isMountActive(container, expectedScope) || seq !== viewState.runSeq || viewState.selectedRunId !== runId)
      return;
    setSelectedRun(detail);
    if (!preserveDraft && previousRunId !== runId) {
      viewState.decisionNote = "";
    }
    syncCheckpointDefaults(detail);
    renderContainer(container, expectedScope);
  } catch (error) {
    if (!isMountActive(container, expectedScope) || seq !== viewState.runSeq || viewState.selectedRunId !== runId)
      return;
    setSelectedRun(null);
    viewState.errorBanner = error.message || "无法读取运行详情";
    renderContainer(container, expectedScope);
  }
}

async function selectSession(container, expectedScope, sessionId) {
  const seq = ++viewState.sessionSeq;
  viewState.selectedSessionId = sessionId || null;
  viewState.errorBanner = "";
  if (!sessionId) {
    viewState.selectedSession = null;
    viewState.suggestedActions = [];
    renderContainer(container, expectedScope);
    return;
  }
  renderContainer(container, expectedScope);
  try {
    const detail = await fetchSessionDetail(sessionId);
    if (
      !isMountActive(container, expectedScope) ||
      seq !== viewState.sessionSeq ||
      viewState.selectedSessionId !== sessionId
    )
      return;
    viewState.selectedSession = detail;
    renderContainer(container, expectedScope);
  } catch (error) {
    if (
      !isMountActive(container, expectedScope) ||
      seq !== viewState.sessionSeq ||
      viewState.selectedSessionId !== sessionId
    )
      return;
    viewState.selectedSession = null;
    viewState.suggestedActions = [];
    viewState.errorBanner = error.message || "无法读取监管者会话";
    renderContainer(container, expectedScope);
  }
}

function renderProfilesAndLaunchSection(container, expectedScope) {
  const profileCards = viewState.profiles.length
    ? node(
        "div",
        { className: "autopilot-profile-list" },
        ...viewState.profiles.map((profile) =>
          node(
            "div",
            {
              className: `autopilot-profile-card${viewState.launchMode === "profile" && viewState.launchProfile === profile.name ? " selected" : ""}`,
              "data-autopilot-profile": profile.name,
            },
            node(
              "div",
              { className: "autopilot-card-head" },
              node("strong", {}, profile.name),
              node(
                "div",
                { className: "autopilot-inline-badges" },
                badge(profile.project, "gray"),
                badge(profile.workflow, "gray"),
              ),
            ),
            node(
              "div",
              { className: "autopilot-meta" },
              `模式: ${profile.mode} · 默认门禁: ${profile.default_gate} · 人工检查点: ${(profile.human_checkpoints || []).join(", ") || "无"}`,
            ),
            row(
              button(
                "选为启动项 / Use",
                () => {
                  viewState.launchMode = "profile";
                  viewState.launchProfile = profile.name;
                  renderContainer(container, expectedScope);
                },
                "secondary small",
                { disabled: viewState.busy, "data-autopilot-use-profile": profile.name },
              ),
              button(
                "载入编辑 / Edit",
                async () => {
                  const detail = await api(`/api/autopilot/profiles/${encodeURIComponent(profile.name)}`);
                  if (!isMountActive(container, expectedScope)) return;
                  viewState.launchMode = "inline";
                  viewState.launchProfileName = detail.name;
                  viewState.launchFormat = "yaml";
                  viewState.launchContent = detail.yaml || "";
                  renderContainer(container, expectedScope);
                  notify(`已载入配置 ${detail.name}`);
                },
                "secondary small",
                { disabled: viewState.busy, "data-autopilot-inspect-profile": profile.name },
              ),
              button(
                "删除 / Delete",
                () =>
                  runMutation(container, expectedScope, async () => {
                    viewState.errorBanner = "";
                    try {
                      await api(`/api/autopilot/profiles/${encodeURIComponent(profile.name)}`, undefined, "DELETE");
                      if (!isMountActive(container, expectedScope)) return;
                      if (viewState.launchProfile === profile.name) {
                        viewState.launchProfile = "";
                      }
                      notify(`已删除配置 ${profile.name}`);
                      await reloadAll(container, expectedScope);
                    } catch (error) {
                      if (!isMountActive(container, expectedScope)) return;
                      viewState.errorBanner = error.message;
                    }
                  }),
                "text-button danger small",
                { disabled: viewState.busy, "data-autopilot-delete-profile": profile.name },
              ),
            ),
          ),
        ),
      )
    : empty("暂无已保存的 Autopilot Profile。在右侧粘贴 3-5 行 YAML/JSON 配置即可保存或直接启动。");

  const modeToggle = row(
    button(
      "使用已保存配置 / Saved Profile",
      () => {
        viewState.launchMode = "profile";
        renderContainer(container, expectedScope);
      },
      viewState.launchMode === "profile" ? "primary small" : "secondary small",
      { disabled: viewState.busy, "data-launch-mode": "profile" },
    ),
    button(
      "内联 YAML/JSON / Inline Config",
      () => {
        viewState.launchMode = "inline";
        renderContainer(container, expectedScope);
      },
      viewState.launchMode === "inline" ? "primary small" : "secondary small",
      { disabled: viewState.busy, "data-launch-mode": "inline" },
    ),
  );

  const sourceControls =
    viewState.launchMode === "profile"
      ? node(
          "div",
          {},
          node(
            "label",
            {},
            "选择已保存 Profile / Saved Profile",
            node(
              "select",
              {
                value: viewState.launchProfile,
                disabled: viewState.busy,
                "data-autopilot-launch-profile": "1",
                onchange: (event) => {
                  viewState.launchProfile = event.target.value;
                },
              },
              ...(viewState.profiles.length
                ? viewState.profiles.map((p) =>
                    node(
                      "option",
                      { value: p.name, selected: p.name === viewState.launchProfile },
                      `${p.name} (${p.project} · ${p.workflow})`,
                    ),
                  )
                : [node("option", { value: "" }, "请先保存配置或切换到内联配置")]),
            ),
          ),
        )
      : node(
          "div",
          {},
          node(
            "div",
            { className: "form-grid" },
            node(
              "label",
              {},
              "配置名称（保存时使用）/ Profile Name",
              node("input", {
                type: "text",
                value: viewState.launchProfileName,
                placeholder: "例如：train-opt",
                "data-autopilot-profile-name": "1",
                oninput: (event) => {
                  viewState.launchProfileName = event.target.value;
                },
              }),
            ),
            node(
              "label",
              {},
              "配置格式 / Format",
              node(
                "select",
                {
                  value: viewState.launchFormat,
                  "data-autopilot-format": "1",
                  onchange: (event) => {
                    viewState.launchFormat = event.target.value;
                  },
                },
                node("option", { value: "yaml", selected: viewState.launchFormat === "yaml" }, "YAML (.yaml)"),
                node("option", { value: "json", selected: viewState.launchFormat === "json" }, "JSON (.json)"),
                node("option", { value: "toml", selected: viewState.launchFormat === "toml" }, "TOML (.toml)"),
              ),
            ),
          ),
          node(
            "label",
            {},
            "声明式配置内容（3-5 行即可启动）/ Config Content",
            node("textarea", {
              className: "mono autopilot-config-editor",
              rows: 7,
              value: viewState.launchContent,
              "data-autopilot-config-text": "1",
              oninput: (event) => {
                viewState.launchContent = event.target.value;
              },
            }),
          ),
          row(
            button(
              "插入示例配置 / Starter YAML",
              () => {
                viewState.launchFormat = "yaml";
                viewState.launchContent = buildStarterYaml(app.project);
                renderContainer(container, expectedScope);
              },
              "secondary small",
              { disabled: viewState.busy, "data-autopilot-insert-starter": "1" },
            ),
            button(
              "保存为复用配置 / Save Profile",
              () =>
                runMutation(container, expectedScope, async () => {
                  const name = viewState.launchProfileName.trim();
                  if (!name) {
                    viewState.errorBanner = "请先填写配置名称（Profile Name）";
                    return;
                  }
                  viewState.errorBanner = "";
                  try {
                    const saved = await api("/api/autopilot/profiles", {
                      name,
                      content: viewState.launchContent,
                      format: viewState.launchFormat,
                      overwrite: true,
                    });
                    if (!isMountActive(container, expectedScope)) return;
                    viewState.launchProfile = saved.name;
                    notify(`已保存 Autopilot 配置 ${saved.name}`);
                    await reloadAll(container, expectedScope);
                  } catch (error) {
                    if (!isMountActive(container, expectedScope)) return;
                    viewState.errorBanner = error.message;
                  }
                }),
              "secondary small",
              { disabled: viewState.busy, "data-autopilot-save-profile": "1" },
            ),
          ),
        );

  const launchForm = node(
    "form",
    {
      "data-autopilot-launch-form": "1",
      onsubmit: async (event) => {
        event.preventDefault();
        await runMutation(container, expectedScope, async () => {
          viewState.errorBanner = "";
          const payload = {
            advance: Boolean(viewState.launchAutoAdvance),
          };
          if (viewState.launchMode === "profile") {
            if (!viewState.launchProfile) {
              viewState.errorBanner = "请选择一个已保存的配置，或切换到内联配置模式。";
              return;
            }
            payload.profile = viewState.launchProfile;
          } else {
            payload.content = viewState.launchContent;
            payload.format = viewState.launchFormat;
          }
          const goalText = viewState.launchGoal.trim();
          if (goalText) payload.goal = goalText;
          const gates = parseGateList(viewState.launchHumanGates);
          if (gates.length) payload.human_gates = gates;

          try {
            const created = await api("/api/autopilot/runs", payload);
            if (!isMountActive(container, expectedScope)) return;
            viewState.selectedRunId = created.run_id;
            setSelectedRun(created);
            syncCheckpointDefaults(created);
            notify(`已创建 Autopilot 运行 ${created.run_id} (${created.status})`);
            await reloadAll(container, expectedScope, { preserveRun: true, preserveSession: true });
          } catch (error) {
            if (!isMountActive(container, expectedScope)) return;
            viewState.errorBanner = error.message;
          }
        });
      },
    },
    modeToggle,
    sourceControls,
    node(
      "div",
      { className: "form-grid" },
      node(
        "label",
        {},
        "覆盖目标（可选）/ Goal Override",
        node("input", {
          type: "text",
          value: viewState.launchGoal,
          placeholder: "覆盖配置中的 goal 字段…",
          "data-autopilot-goal": "1",
          oninput: (event) => {
            viewState.launchGoal = event.target.value;
          },
        }),
      ),
      node(
        "label",
        {},
        "额外人工检查点 / Extra Human Gates",
        node("input", {
          type: "text",
          value: viewState.launchHumanGates,
          placeholder: "例如：kernel/assess, final_accept",
          "data-autopilot-gates": "1",
          oninput: (event) => {
            viewState.launchHumanGates = event.target.value;
          },
        }),
      ),
    ),
    node(
      "label",
      { className: "field-check" },
      node("input", {
        type: "checkbox",
        checked: viewState.launchAutoAdvance,
        "data-autopilot-advance": "1",
        onchange: (event) => {
          viewState.launchAutoAdvance = Boolean(event.target.checked);
        },
      }),
      "创建后立即自动推进 / Auto-advance immediately (默认关闭以避免阻塞 HTTP 请求)",
    ),
    row(
      node(
        "button",
        {
          type: "submit",
          className: "primary",
          disabled: viewState.busy,
          "data-autopilot-start-run": "1",
        },
        "▶ 启动 Autopilot 运行 / Launch Run",
      ),
    ),
  );

  return panel(
    "配置管理与快速启动 / Saved Profiles & Quick Launch",
    "复用已保存 Profile 或粘贴 3-5 行声明式 YAML/JSON/TOML 配置，冻结清单并安全启动只读工作流。",
    node(
      "div",
      { className: "autopilot-grid" },
      node("div", {}, node("h3", {}, `已保存配置 (${viewState.profiles.length})`), profileCards),
      node("div", {}, node("h3", {}, "快速启动 / Quick Launch"), launchForm),
    ),
  );
}

function renderReviewVerdicts(report) {
  if (!Array.isArray(report.review_verdicts) || !report.review_verdicts.length) return null;
  const rows = report.review_verdicts.map((rv) => {
    const source = rv.carried_from_round
      ? ` (沿用第 ${rv.carried_from_round} 轮 / carried from round ${rv.carried_from_round}, run ${rv.carried_from_run_id})`
      : "";
    return `${rv.node}=${rv.verdict || "unknown"}${source}`;
  });
  if (Array.isArray(report.skipped_by_triage) && report.skipped_by_triage.length) {
    rows.push(`分诊跳过 / Skipped by triage: ${report.skipped_by_triage.join(", ")}`);
  }
  return node("div", { className: "autopilot-meta" }, `审查结论: ${rows.join(" · ")}`);
}

function renderDecisionCard(container, expectedScope, run) {
  const pending = run?.pending_decision;
  if (
    !run ||
    !["awaiting_decision", "awaiting_acceptance"].includes(run.status) ||
    !pending ||
    typeof pending !== "object"
  ) {
    return null;
  }
  const allowed = new Set(Array.isArray(pending.options) ? pending.options : ["approve", "revise", "abort"]);
  const isAcceptance = run.status === "awaiting_acceptance";

  const submitDecision = (action) =>
    runMutation(container, expectedScope, async () => {
      const originRunId = run.run_id;
      const noteText = viewState.decisionNote.trim();
      if (action === "revise" && !noteText) {
        viewState.errorBanner = "退回修改 (revise) 需要填写决策备注说明调整意见。";
        return;
      }
      viewState.errorBanner = "";
      try {
        const updated = await api(`/api/autopilot/runs/${encodeURIComponent(originRunId)}/decide`, {
          action,
          decision_id: pending.decision_id,
          note: noteText || null,
          advance: false,
        });
        if (!isMountActive(container, expectedScope)) return;
        if (viewState.selectedRunId === originRunId) {
          setSelectedRun(updated);
          if (viewState.decisionNote.trim() === noteText) {
            viewState.decisionNote = "";
          }
          syncCheckpointDefaults(updated);
        }
        notify(`已提交检查点决策: ${action} (${updated.status})`);
        await reloadAll(container, expectedScope, { preserveRun: true, preserveSession: true });
      } catch (error) {
        if (!isMountActive(container, expectedScope)) return;
        if (viewState.selectedRunId === originRunId) {
          if (error.status === 409) {
            await selectRun(container, expectedScope, originRunId, { preserveDraft: true });
          }
          if (isMountActive(container, expectedScope) && viewState.selectedRunId === originRunId) {
            viewState.errorBanner = error.message;
          }
        }
      }
    });

  const acceptanceBox =
    isAcceptance && run.acceptance_report
      ? node(
          "div",
          { className: "autopilot-acceptance-summary" },
          node(
            "div",
            { className: "autopilot-inline-badges" },
            reviewBadge(run) ?? (!run.acceptance_report.all_reviews_approved || pending.all_reviews_approved === false
              ? badge("审查需关注 / Review needs attention", "amber")
              : null),
            badge(`Manifest ${short(run.acceptance_report.manifest_digest)}`, "gray"),
            cleanText(run.acceptance_report.evidence_trust_level)
              ? badge(
                  `trust: ${cleanText(run.acceptance_report.evidence_trust_level)}`,
                  run.acceptance_report.measured_adoption_eligible === true ? "green" : "amber",
                )
              : null,
            typeof run.acceptance_report.measured_adoption_eligible === "boolean"
              ? badge(
                  `measured_adoption_eligible: ${run.acceptance_report.measured_adoption_eligible ? "yes" : "no"}`,
                  run.acceptance_report.measured_adoption_eligible ? "green" : "amber",
                )
              : null,
          ),
          renderReviewVerdicts(run.acceptance_report),
        )
      : null;

  return node(
    "div",
    {
      className: "autopilot-decision-card",
      "data-autopilot-decision-card": "1",
      "data-decision-id": pending.decision_id,
    },
    node(
      "div",
      { className: "autopilot-card-head" },
      node(
        "h3",
        {},
        isAcceptance
          ? "⚑ 最终人工验收 / Final Human Acceptance"
          : "⚑ 待审批人工检查点 / Pending Human Checkpoint",
      ),
      node(
        "div",
        { className: "autopilot-inline-badges" },
        badge(pending.short_node || pending.node, "amber"),
        badge(pending.phase || "before", "gray"),
        badge(`Round ${pending.round ?? run.round}`, "gray"),
      ),
    ),
    node(
      "div",
      { className: "autopilot-meta mono" },
      `decision_id=${pending.decision_id} · kind=${pending.kind || "node_checkpoint"} · role=${pending.role || "operator"}${pending.expires_at ? ` · expires=${pending.expires_at}` : ""}`,
    ),
    node("p", { className: "autopilot-decision-summary" }, pending.summary || "等待操作者决策。"),
    acceptanceBox,
    node(
      "label",
      {},
      "决策备注 / Decision Note（选择退回修改 Revise 时必填）",
      node("textarea", {
        className: "compact-textarea",
        rows: 3,
        value: viewState.decisionNote,
        placeholder: "输入批准备注、修改建议或中止原因…",
        "data-autopilot-decision-note": "1",
        oninput: (event) => {
          viewState.decisionNote = event.target.value;
        },
      }),
    ),
    row(
      ...(pending.decision_card?.allowed_actions || []).filter((action) => allowed.has(action)).map((action) =>
        button(action === "continue_specialists" ? "继续专家审查 / Continue specialists" : action,
          () => submitDecision(action), "secondary", { disabled: viewState.busy, "data-autopilot-decide": action }),
      ),
      button("✓ 同意通过 / Approve", () => submitDecision("approve"), "primary", {
        disabled: viewState.busy || !allowed.has("approve"),
        "data-autopilot-decide": "approve",
      }),
      button("↺ 退回修改 / Revise", () => submitDecision("revise"), "secondary", {
        disabled: viewState.busy || !allowed.has("revise"),
        "data-autopilot-decide": "revise",
      }),
      allowed.has("retry")
        ? button("重试 / Retry", () => submitDecision("retry"), "secondary", {
            disabled: viewState.busy,
            "data-autopilot-decide": "retry",
          })
        : null,
      button("✕ 中止运行 / Abort", () => submitDecision("abort"), "secondary danger", {
        disabled: viewState.busy || !allowed.has("abort"),
        "data-autopilot-decide": "abort",
      }),
    ),
  );
}

function renderRunDetail(container, expectedScope, run) {
  if (!run) {
    return empty("从左侧选择一个 Autopilot 运行以查看叶子进度、预算汇总、检查点与进度事件。");
  }
  const leaves = Array.isArray(run.leaves) ? run.leaves : [];
  const nodeStates = run.node_states || {};
  const completedCount = leaves.filter((leaf) => nodeStates[leaf.path]?.status === "completed").length;
  const maxRounds = run.config?.budget?.max_rounds ?? 1;
  const editable = !NON_EDITABLE_STATUSES.has(run.status);
  const stoppable = !TERMINAL_STATUSES.has(run.status);
  const canAdvance = run.status === "running" || run.status === "waiting_external";

  const metrics = node(
    "div",
    { className: "autopilot-metrics" },
    node(
      "div",
      { className: "autopilot-metric" },
      node("small", {}, "轮次 / Round"),
      node("strong", {}, `${run.round} / ${maxRounds}`),
    ),
    node(
      "div",
      { className: "autopilot-metric" },
      node("small", {}, "叶子进度 / Leaves"),
      node("strong", {}, `${completedCount} / ${leaves.length}`),
    ),
    node(
      "div",
      { className: "autopilot-metric" },
      node("small", {}, "预算 / Budget"),
      node("strong", {}, formatBudgetSummary(run)),
    ),
    node(
      "div",
      { className: "autopilot-metric" },
      node("small", {}, "最终验收 / Final Accept"),
      node("strong", {}, run.config?.auto_accept ? "auto · 自动" : "human · 人工"),
    ),
  );

  const actionControls = node(
    "div",
    { className: "autopilot-run-controls" },
    row(
      button(
        "▶ 推进一步 / Advance",
        () =>
          runMutation(container, expectedScope, async () => {
            const originRunId = run.run_id;
            viewState.errorBanner = "";
            try {
              const updated = await api(`/api/autopilot/runs/${encodeURIComponent(originRunId)}/advance`, {});
              if (!isMountActive(container, expectedScope)) return;
              if (viewState.selectedRunId === originRunId) {
                setSelectedRun(updated);
                syncCheckpointDefaults(updated);
              }
              notify(`运行 ${updated.run_id} 已推进 -> ${updated.status}`);
              await reloadAll(container, expectedScope, { preserveRun: true, preserveSession: true });
            } catch (error) {
              if (!isMountActive(container, expectedScope)) return;
              if (viewState.selectedRunId === originRunId) {
                viewState.errorBanner = error.message;
              }
            }
          }),
        "primary small",
        { disabled: viewState.busy || !canAdvance, "data-autopilot-advance-run": "1" },
      ),
      node("input", {
        type: "text",
        className: "autopilot-stop-input",
        value: viewState.stopReason,
        placeholder: "停止原因（可选）/ Stop reason",
        disabled: viewState.busy || !stoppable,
        "data-autopilot-stop-reason": "1",
        oninput: (event) => {
          viewState.stopReason = event.target.value;
        },
      }),
      button(
        "■ 停止运行 / Stop",
        () =>
          runMutation(container, expectedScope, async () => {
            const originRunId = run.run_id;
            const submittedReason = viewState.stopReason.trim();
            viewState.errorBanner = "";
            try {
              const payload = submittedReason ? { reason: submittedReason } : {};
              const updated = await api(`/api/autopilot/runs/${encodeURIComponent(originRunId)}/stop`, payload);
              if (!isMountActive(container, expectedScope)) return;
              if (viewState.selectedRunId === originRunId) {
                setSelectedRun(updated);
                if (viewState.stopReason.trim() === submittedReason) {
                  viewState.stopReason = "";
                }
              }
              notify(`运行 ${updated.run_id} 状态 -> ${updated.status}`);
              await reloadAll(container, expectedScope, { preserveRun: true, preserveSession: true });
            } catch (error) {
              if (!isMountActive(container, expectedScope)) return;
              if (viewState.selectedRunId === originRunId) {
                viewState.errorBanner = error.message;
              }
            }
          }),
        "secondary danger small",
        { disabled: viewState.busy || !stoppable, "data-autopilot-stop-run": "1" },
      ),
      button(
        "绑定监管者 / Bind Chat",
        async () => {
          viewState.bindSelectedRun = true;
          await sendSupervisorMessage(container, expectedScope, "status", { forceBindRunId: run.run_id });
        },
        "secondary small",
        { disabled: viewState.busy, "data-autopilot-bind-run": "1" },
      ),
    ),
  );

  const toggleCheckpoint = (targetNode, mode, when) =>
    runMutation(container, expectedScope, async () => {
      const originRunId = run.run_id;
      viewState.errorBanner = "";
      const effectiveWhen = targetNode === "final_accept" ? "after" : when;
      try {
        const updated = await api(`/api/autopilot/runs/${encodeURIComponent(originRunId)}/checkpoint`, {
          node: targetNode,
          mode,
          when: effectiveWhen,
        });
        if (!isMountActive(container, expectedScope)) return;
        if (viewState.selectedRunId === originRunId) {
          setSelectedRun(updated);
          syncCheckpointDefaults(updated);
        }
        notify(`已更新检查点 ${targetNode} -> ${mode} (${effectiveWhen})`);
        await reloadAll(container, expectedScope, { preserveRun: true, preserveSession: true });
      } catch (error) {
        if (!isMountActive(container, expectedScope)) return;
        if (viewState.selectedRunId === originRunId) {
          viewState.errorBanner = error.message;
        }
      }
    });

  const checkpointTargets = [...leaves.map((leaf) => leaf.short_path), "final_accept"];
  const checkpointBar = editable
    ? node(
        "div",
        { className: "autopilot-checkpoint-bar", "data-autopilot-checkpoint-bar": "1" },
        node("strong", {}, "运行中检查点切换 / Mid-flight Checkpoint Toggle"),
        node(
          "div",
          { className: "autopilot-checkpoint-controls" },
          node(
            "select",
            {
              value: viewState.cpNode,
              disabled: viewState.busy,
              "aria-label": "检查点目标节点",
              "data-autopilot-cp-node": "1",
              onchange: (event) => {
                viewState.cpNode = event.target.value;
                if (viewState.cpNode === "final_accept") viewState.cpWhen = "after";
                renderContainer(container, expectedScope);
              },
            },
            ...checkpointTargets.map((target) =>
              node("option", { value: target, selected: target === viewState.cpNode }, target),
            ),
          ),
          node(
            "select",
            {
              value: viewState.cpMode,
              disabled: viewState.busy,
              "aria-label": "检查点模式",
              "data-autopilot-cp-mode": "1",
              onchange: (event) => {
                viewState.cpMode = event.target.value;
              },
            },
            node("option", { value: "human", selected: viewState.cpMode === "human" }, "human · 人工审批"),
            node("option", { value: "auto", selected: viewState.cpMode === "auto" }, "auto · 自动通过"),
          ),
          node(
            "select",
            {
              value: viewState.cpNode === "final_accept" ? "after" : viewState.cpWhen,
              disabled: viewState.busy || viewState.cpNode === "final_accept",
              "aria-label": "检查点触发时机",
              "data-autopilot-cp-when": "1",
              onchange: (event) => {
                viewState.cpWhen = event.target.value;
              },
            },
            node("option", { value: "before", selected: viewState.cpWhen === "before" }, "before · 节点前"),
            node("option", { value: "after", selected: viewState.cpWhen === "after" }, "after · 节点后"),
            node("option", { value: "both", selected: viewState.cpWhen === "both" }, "both · 前后均停"),
          ),
          button(
            "应用检查点 / Apply",
            () => toggleCheckpoint(viewState.cpNode, viewState.cpMode, viewState.cpWhen),
            "secondary small",
            { disabled: viewState.busy, "data-autopilot-cp-apply": "1" },
          ),
        ),
      )
    : null;

  const leafRows = leaves.map((leaf) => {
    const nstate = nodeStates[leaf.path] || {};
    const gate = effectiveCheckpointForLeaf(run, leaf.path);
    const nextMode = gate.mode === "human" ? "auto" : "human";
    const summaryText = nstate.summary || "—";
    return [
      node(
        "div",
        {},
        node("strong", { className: "mono" }, leaf.short_path),
        leaf.readonly_safe ? null : node("div", { className: "autopilot-meta" }, "需要工作区授权 / write-shell"),
      ),
      badge(leaf.role, "gray"),
      node(
        "div",
        {},
        statusBadge(nstate.status || "pending"),
        nstate.attempts ? node("small", { className: "muted" }, ` ×${nstate.attempts}`) : null,
      ),
      badge(`${gate.mode} · ${gate.when}`, gate.mode === "human" ? "amber" : "gray"),
      nstate.verdict ? statusBadge(nstate.verdict) : "—",
      node("span", { title: summaryText }, summaryText.length > 80 ? `${summaryText.slice(0, 80)}…` : summaryText),
      editable
        ? button(
            nextMode === "human" ? "设为人工 / Pause" : "恢复自动 / Auto",
            () => toggleCheckpoint(leaf.short_path, nextMode, gate.when || "before"),
            "text-button small",
            { disabled: viewState.busy, "data-autopilot-leaf-toggle": leaf.short_path },
          )
        : "—",
    ];
  });

  const events = Array.isArray(run.events) ? run.events : [];
  const eventsNode = node(
    "details",
    { open: events.length > 0 && events.length <= 12 },
    node("summary", {}, `近期进度事件 / Recent Events (${events.length})`),
    events.length
      ? node(
          "div",
          { className: "autopilot-events-list", "data-autopilot-events": "1" },
          ...[...events].reverse().map((ev) =>
            node(
              "div",
              { className: "autopilot-event-row" },
              badge(ev.event || "event", "gray"),
              node("span", { className: "mono muted" }, ev.timestamp || ""),
              node("span", { className: "autopilot-event-details mono" }, JSON.stringify(ev.details || {})),
            ),
          ),
        )
      : empty("暂无记录的进度事件。"),
  );

  const { preset, id } = run.workflow || {};
  const workflowLabel = preset === "engineering-review" && id && id !== "ergora-orthogonal-review"
    ? `${preset} (${id})` : preset || id || "";
  const reportNode = run.acceptance_report
    ? node(
        "details",
        {},
        node("summary", {}, "验收报告详情 / Acceptance Report"),
        renderReviewVerdicts(run.acceptance_report),
        pre(run.acceptance_report),
      )
    : null;

  return node(
    "div",
    { className: "autopilot-run-detail", "data-autopilot-run-detail": run.run_id },
    node(
      "div",
      { className: "autopilot-card-head" },
      node(
        "div",
        {},
        node("h3", { className: "mono" }, run.run_id),
        node(
          "div",
          { className: "autopilot-meta" },
          `${run.project} · ${workflowLabel}@${run.workflow?.version || ""} · Goal: ${run.initial_context?.goal || "—"}`,
        ),
      ),
      node("div", { className: "autopilot-inline-badges" }, statusBadge(run.status), reviewBadge(run)),
    ),
    run.stop_reason ? node("div", { className: "info-bar" }, `原因 / Reason: ${run.stop_reason}`) : null,
    metrics,
    actionControls,
    renderDecisionCard(container, expectedScope, run),
    renderAdmissionSection(run),
    renderAdvisoryBlockersSection(run),
    renderSearchPathSection(
      run,
      viewState.selectedTrajectoryRunId === run.run_id && viewState.selectedTrajectoryFence === runFenceKey(run)
        ? viewState.selectedTrajectory
        : null,
    ),
    row(
      button(
        "探索路径轨迹 / Load Search-Path",
        async () => {
          const originRunId = run.run_id;
          const originFence = runFenceKey(run);
          const trajSeq = ++viewState.trajectorySeq;
          try {
            const payload = await api(`/api/autopilot/runs/${encodeURIComponent(originRunId)}/trajectory`);
            if (
              !isMountActive(container, expectedScope) ||
              viewState.selectedRunId !== originRunId ||
              runFenceKey(viewState.selectedRun) !== originFence ||
              viewState.trajectorySeq !== trajSeq
            ) {
              return;
            }
            viewState.errorBanner = "";
            viewState.selectedTrajectoryRunId = originRunId;
            viewState.selectedTrajectoryFence = originFence;
            viewState.selectedTrajectory = payload?.trajectory || null;
            renderContainer(container, expectedScope);
          } catch (error) {
            if (
              !isMountActive(container, expectedScope) ||
              viewState.selectedRunId !== originRunId ||
              runFenceKey(viewState.selectedRun) !== originFence ||
              viewState.trajectorySeq !== trajSeq
            ) {
              return;
            }
            viewState.errorBanner = error.message || "无法读取探索路径轨迹";
            renderContainer(container, expectedScope);
          }
        },
        "secondary small",
        { disabled: viewState.busy, "data-autopilot-load-trajectory": "1" },
      ),
    ),
    checkpointBar,
    node("h3", {}, "工作流叶子节点进度 / Leaf Progress"),
    table(
      ["节点 / Leaf", "角色 / Role", "状态 / Status", "检查点 / Gate", "结论 / Verdict", "摘要 / Summary", "操作"],
      leafRows,
    ),
    reportNode,
    eventsNode,
  );
}

function renderRunsDashboardSection(container, expectedScope) {
  const projectIds = (app.bootstrap?.projects || []).map((p) => p.id);
  const projectOptions = [["", "全部项目 / All Projects"], ...projectIds.map((id) => [id, id])];

  const filterBar = node(
    "div",
    { className: "autopilot-filter-bar" },
    node(
      "select",
      {
        value: viewState.filterProject,
        "aria-label": "按项目筛选运行",
        "data-autopilot-filter-project": "1",
        onchange: (event) => {
          viewState.filterProject = event.target.value;
          reloadAll(container, expectedScope);
        },
      },
      ...projectOptions.map(([val, label]) =>
        node("option", { value: val, selected: val === viewState.filterProject }, label),
      ),
    ),
    node(
      "select",
      {
        value: viewState.filterStatus,
        "aria-label": "按状态筛选运行",
        "data-autopilot-filter-status": "1",
        onchange: (event) => {
          viewState.filterStatus = event.target.value;
          reloadAll(container, expectedScope);
        },
      },
      ...RUN_STATUS_FILTERS.map(([val, label]) =>
        node("option", { value: val, selected: val === viewState.filterStatus }, label),
      ),
    ),
    button(
      "↻ 刷新 / Refresh",
      () => reloadAll(container, expectedScope),
      "secondary small",
      { "data-autopilot-refresh": "1" },
    ),
  );

  const runList = viewState.runs.length
    ? node(
        "div",
        { className: "autopilot-run-list", "data-autopilot-run-list": "1" },
        ...viewState.runs.map((item) =>
          node(
            "button",
            {
              type: "button",
              className: `autopilot-run-item${item.run_id === viewState.selectedRunId ? " selected" : ""}`,
              "data-autopilot-run-id": item.run_id,
              onclick: () => selectRun(container, expectedScope, item.run_id),
            },
            node(
              "div",
              { className: "autopilot-card-head" },
              node("strong", { className: "mono" }, item.run_id),
              node("div", { className: "autopilot-inline-badges" }, statusBadge(item.status), reviewBadge(item, true)),
            ),
            node(
              "div",
              { className: "autopilot-meta" },
              `${item.project} · ${item.workflow} · Round ${item.round}${item.pending_node ? ` · ⚑ ${item.pending_node}` : ""}`,
            ),
          ),
        ),
      )
    : empty("暂无符合条件的 Autopilot 运行记录。");

  return panel(
    "运行监控与检查点审批 / Runs Dashboard & Leaf Progress",
    "实时查看每个 Autopilot 运行的叶子进度、预算消耗、待审批检查点卡片，并可在运行中动态切换任意节点检查点。",
    filterBar,
    node("div", { className: "task-layout" }, runList, renderRunDetail(container, expectedScope, viewState.selectedRun)),
  );
}

async function sendSupervisorMessage(container, expectedScope, rawMessage, { forceBindRunId = null } = {}) {
  const message = String(rawMessage || "").trim();
  if (!message) return;
  await runMutation(container, expectedScope, async () => {
    const originSessionId = viewState.selectedSessionId;
    const originRunId = viewState.selectedRunId;
    viewState.errorBanner = "";
    const payload = { message };
    if (originSessionId) payload.session_id = originSessionId;
    const runToBind = forceBindRunId || (viewState.bindSelectedRun ? originRunId : null);
    if (runToBind) payload.run_id = runToBind;
    if (!originSessionId && app.project) payload.project = app.project;

    try {
      const turn = await api("/api/autopilot/chat", payload);
      if (!isMountActive(container, expectedScope)) return;
      if (viewState.chatInput.trim() === message) {
        viewState.chatInput = "";
      }
      const sameSessionContext = viewState.selectedSessionId === originSessionId;
      if (sameSessionContext) {
        viewState.selectedSessionId = turn.session_id;
        viewState.suggestedActions = Array.isArray(turn.suggested_actions) ? turn.suggested_actions : [];
        viewState.selectedSession = {
          ...(viewState.selectedSession || {}),
          session_id: turn.session_id,
          project: turn.project ?? viewState.selectedSession?.project ?? null,
          profile_name: turn.profile_name ?? null,
          active_run_id: turn.run_id ?? null,
          transcript: Array.isArray(turn.transcript) ? turn.transcript : [],
        };
      }
      if (turn.run_id && sameSessionContext && viewState.selectedRunId === originRunId) {
        viewState.selectedRunId = turn.run_id;
      }
      await reloadAll(container, expectedScope, { preserveRun: true, preserveSession: true });
    } catch (error) {
      if (!isMountActive(container, expectedScope)) return;
      if (viewState.selectedSessionId === originSessionId) {
        viewState.errorBanner = error.message;
      }
    }
  });
}

function buildTranscriptElements(transcript) {
  if (!Array.isArray(transcript) || !transcript.length) {
    return [
      empty(
        "发送中/英文指令与模板监管者交互，例如：profiles / 配置列表、use profile <name> / 使用配置 <名>、status / 需要我决策、pause <node> / 暂停 <节点>、approve <decision_id> / 同意 <decision_id>。",
      ),
    ];
  }
  return transcript.map((entry) => {
    const isUser = entry.role === "user";
    return node(
      "div",
      { className: `autopilot-chat-bubble ${isUser ? "user" : "supervisor"}` },
      node(
        "div",
        { className: "autopilot-chat-meta" },
        node("strong", {}, isUser ? "操作者 / You" : "模板监管者 / Supervisor"),
        entry.intent ? badge(entry.intent, "gray") : null,
        entry.timestamp ? node("small", { className: "muted mono" }, entry.timestamp) : null,
      ),
      node("div", { className: "autopilot-chat-body" }, entry.text || ""),
    );
  });
}

function renderSupervisorChatSection(container, expectedScope) {
  const session = viewState.selectedSession;
  const transcript = Array.isArray(session?.transcript) ? session.transcript : [];
  const allChips = [];
  for (const chip of [...viewState.suggestedActions, ...QUICK_SUPERVISOR_CHIPS]) {
    if (chip && !allChips.includes(chip)) allChips.push(chip);
  }

  const sessionBar = node(
    "div",
    { className: "autopilot-filter-bar" },
    node(
      "select",
      {
        value: viewState.selectedSessionId || "",
        "aria-label": "选择监管者会话",
        "data-autopilot-session-select": "1",
        onchange: (event) => selectSession(container, expectedScope, event.target.value),
      },
      node("option", { value: "", selected: !viewState.selectedSessionId }, "＋ 新建会话 / New Session"),
      ...viewState.sessions.map((item) =>
        node(
          "option",
          { value: item.session_id, selected: item.session_id === viewState.selectedSessionId },
          `${item.session_id}${item.active_run_id ? ` · run:${item.active_run_id}` : ""}${item.profile_name ? ` · profile:${item.profile_name}` : ""}`,
        ),
      ),
    ),
    button(
      "＋ 新建会话 / New",
      () => selectSession(container, expectedScope, ""),
      "secondary small",
      { disabled: viewState.busy, "data-autopilot-new-session": "1" },
    ),
    button(
      "抽屉查看 / Drawer",
      () => {
        openDrawer({
          title: "Template Supervisor 对话记录",
          subtitle: session?.session_id || "未创建会话",
          content: node("div", { className: "autopilot-chat-transcript" }, ...buildTranscriptElements(transcript)),
          kind: "autopilot-chat",
        });
      },
      "secondary small",
      { "data-autopilot-chat-drawer": "1" },
    ),
  );

  const bindingInfo = node(
    "div",
    { className: "autopilot-inline-badges" },
    badge(`Session: ${session?.session_id || "新建 / new"}`, "gray"),
    session?.profile_name ? badge(`Profile: ${session.profile_name}`, "gray") : null,
    session?.active_run_id ? badge(`Bound Run: ${session.active_run_id}`, "amber") : null,
  );

  const chipsBar = node(
    "div",
    { className: "autopilot-chip-row", "data-autopilot-chips": "1" },
    ...allChips.map((chip) =>
      button(
        chip,
        () => {
          if (chip.includes("<")) {
            viewState.chatInput = chip;
            renderContainer(container, expectedScope);
            return;
          }
          sendSupervisorMessage(container, expectedScope, chip);
        },
        "autopilot-chip",
        { disabled: viewState.busy, "data-autopilot-chip": chip },
      ),
    ),
  );

  const chatForm = node(
    "form",
    {
      className: "autopilot-chat-form",
      "data-autopilot-chat-form": "1",
      onsubmit: async (event) => {
        event.preventDefault();
        await sendSupervisorMessage(container, expectedScope, viewState.chatInput);
      },
    },
    node(
      "label",
      { className: "field-check" },
      node("input", {
        type: "checkbox",
        checked: viewState.bindSelectedRun,
        "data-autopilot-bind-checkbox": "1",
        onchange: (event) => {
          viewState.bindSelectedRun = Boolean(event.target.checked);
        },
      }),
      viewState.selectedRunId
        ? `发送时绑定当前选中运行 (${viewState.selectedRunId}) / Bind selected run`
        : "发送时自动绑定当前选中运行 / Bind selected run",
    ),
    node(
      "div",
      { className: "search-row" },
      node("input", {
        type: "text",
        value: viewState.chatInput,
        placeholder: "输入监管者指令（中文或英文）… 例如：status / 需要我决策 / 暂停 kernel/assess / approve <decision_id>",
        "aria-label": "监管者指令输入",
        "data-autopilot-chat-input": "1",
        oninput: (event) => {
          viewState.chatInput = event.target.value;
        },
      }),
      node(
        "button",
        { type: "submit", className: "primary", disabled: viewState.busy, "data-autopilot-chat-send": "1" },
        "发送 / Send",
      ),
    ),
  );

  return panel(
    "双语模板监管者对话 / Bilingual Template Supervisor Chat",
    "支持中英文自然指令管理配置、查询待审批检查点、动态插入人工门禁或直接审批。",
    sessionBar,
    bindingInfo,
    node(
      "div",
      { className: "autopilot-chat-transcript", "data-autopilot-transcript": "1", "aria-live": "polite" },
      ...buildTranscriptElements(transcript),
    ),
    chipsBar,
    chatForm,
  );
}

function renderContainer(container, expectedScope) {
  const banner = viewState.errorBanner
    ? node("div", { className: "autopilot-error", role: "alert", "data-autopilot-error": "1" }, viewState.errorBanner)
    : null;
  const loadingHint = viewState.loading
    ? node("div", { className: "loading-text", "data-autopilot-loading": "1" }, "正在同步 Autopilot 状态 / Loading Autopilot state…")
    : null;
  const sections = [
    banner,
    loadingHint,
    renderProfilesAndLaunchSection(container, expectedScope),
    renderRunsDashboardSection(container, expectedScope),
    renderSupervisorChatSection(container, expectedScope),
  ].filter(Boolean);
  container.replaceChildren(...sections);
}

export function autopilotView({ refresh } = {}) {
  resetScopeIfNeeded();
  const expectedScope = app.bootstrap?.state_directory || "";
  const container = node("div", { className: "autopilot-workspace", "data-autopilot-root": "1" });
  viewState.activeContainer = container;
  reloadAll(container, expectedScope);
  return [
    heading(
      "Autopilot 自动驾驶控制室",
      "声明式工作流配置、可插拔人工检查点审批卡片与双语 Template Supervisor 会话面板。",
      button(
        "↻ 同步工作空间 / Sync",
        async () => {
          if (typeof refresh === "function") {
            await refresh();
            return;
          }
          if (isMountActive(container, expectedScope)) {
            await reloadAll(container, expectedScope);
          }
        },
        "secondary",
        { "data-autopilot-sync": "1" },
      ),
    ),
    container,
  ];
}
