// Ergora Obsidian Role & Model Routing Matrix:
// Batch-switch Agent backends, models, and reasoning effort across templates
// with explicit preview -> revision-checked confirm (zero silent writes, zero innerHTML).
import { api } from "./api.js";
import { $, node, button, panel, badge, row, empty, table, notify } from "./ui.js";
import { app } from "./state.js";

const KNOWN_EFFORT_FIELDS = ["reasoning_effort", "effort"];
const SHA256_HEX_RE = /^[0-9a-f]{64}$/;

function safeDomId(prefix, raw) {
  return `${prefix}-${String(raw || "item").replace(/[^a-zA-Z0-9_-]/g, "_")}`;
}

export function getToolMeta(modelCatalog, tool) {
  const entry = modelCatalog && typeof modelCatalog === "object" ? modelCatalog[tool] : null;
  if (!entry || typeof entry !== "object") {
    return {
      provider_family: "",
      effort_field: null,
      effort_choices: [],
      suggested_models: [],
    };
  }
  return {
    provider_family: typeof entry.provider_family === "string" ? entry.provider_family : "",
    effort_field: typeof entry.effort_field === "string" && entry.effort_field ? entry.effort_field : null,
    effort_choices: Array.isArray(entry.effort_choices)
      ? entry.effort_choices.map((item) => String(item)).filter(Boolean)
      : [],
    suggested_models: Array.isArray(entry.suggested_models)
      ? entry.suggested_models.map((item) => String(item)).filter(Boolean)
      : [],
  };
}

export function findComponentDefinition(bootstrapTools, role, tool) {
  const list = bootstrapTools && Array.isArray(bootstrapTools[role]) ? bootstrapTools[role] : [];
  return list.find((item) => item && item.tool === tool) || null;
}

export function isMatrixEditableTool(bootstrapTools, role, tool) {
  const component = findComponentDefinition(bootstrapTools, role, tool);
  if (!component) return true;
  if (component.supported === false) return false;
  const required = component.configuration?.required;
  if (!Array.isArray(required)) return true;
  return required.every((field) => field === "tool" || field === "model");
}

export function requiresModelField(bootstrapTools, role, tool) {
  const component = findComponentDefinition(bootstrapTools, role, tool);
  const required = component?.configuration?.required;
  return Array.isArray(required) && required.includes("model");
}

export function supportsModelField(bootstrapTools, role, tool, modelCatalog = null) {
  const entry = modelCatalog && typeof modelCatalog === "object" ? modelCatalog[tool] : null;
  if (entry && typeof entry === "object" && entry.supports_model === false) {
    return false;
  }
  const component = findComponentDefinition(bootstrapTools, role, tool);
  const properties = component?.configuration?.properties;
  if (properties && typeof properties === "object") {
    return Object.prototype.hasOwnProperty.call(properties, "model");
  }
  return true;
}

export function normalizeRoleBinding({
  originalBinding,
  nextTool,
  model,
  effort,
  modelCatalog,
  preserveOtherFields = true,
  allowModel = true,
}) {
  const tool = String(nextTool || "").trim();
  const meta = getToolMeta(modelCatalog, tool);
  const base =
    preserveOtherFields && originalBinding && originalBinding.tool === tool
      ? { ...originalBinding }
      : { tool };
  delete base.model;
  for (const key of KNOWN_EFFORT_FIELDS) {
    delete base[key];
  }
  base.tool = tool;
  const trimmedModel = String(model ?? "").trim();
  if (allowModel && trimmedModel) {
    base.model = trimmedModel;
  }
  const trimmedEffort = String(effort ?? "").trim();
  if (meta.effort_field && trimmedEffort) {
    base[meta.effort_field] = trimmedEffort;
  }
  return base;
}

export function readBindingEffort(binding, modelCatalog) {
  if (!binding || typeof binding !== "object") return "";
  const meta = getToolMeta(modelCatalog, binding.tool);
  if (meta.effort_field && typeof binding[meta.effort_field] === "string") {
    return binding[meta.effort_field];
  }
  for (const field of KNOWN_EFFORT_FIELDS) {
    if (typeof binding[field] === "string" && binding[field]) return binding[field];
  }
  return "";
}

export function summarizeBinding(binding) {
  if (!binding || typeof binding !== "object") return "—";
  const parts = [String(binding.tool || "—")];
  if (binding.model) parts.push(String(binding.model));
  if (binding.reasoning_effort) parts.push(`reasoning=${binding.reasoning_effort}`);
  else if (binding.effort) parts.push(`effort=${binding.effort}`);
  return parts.join(" · ");
}

export function bindingsEqual(left, right) {
  if (!left || !right || typeof left !== "object" || typeof right !== "object") {
    return left === right;
  }
  const leftKeys = Object.keys(left).sort();
  const rightKeys = Object.keys(right).sort();
  if (leftKeys.length !== rightKeys.length) return false;
  return leftKeys.every(
    (key, idx) => key === rightKeys[idx] && JSON.stringify(left[key]) === JSON.stringify(right[key]),
  );
}

export function buildPreviewPayload({ revision, activeTemplate, visibleRoles, drafts }) {
  const changedRoles = visibleRoles.filter(
    (roleItem) => !bindingsEqual(roleItem.binding, drafts.get(roleItem.role) || roleItem.binding),
  );
  const targetRoles = changedRoles.length ? changedRoles : visibleRoles;
  const bindings = {};
  for (const roleItem of targetRoles) {
    const draft = drafts.get(roleItem.role);
    if (draft) bindings[roleItem.role] = { ...draft };
  }
  const payload = { revision, bindings };
  if (activeTemplate) payload.template = activeTemplate;
  return payload;
}

export function roleMatrixPanel(data, base, { refresh }) {
  const controlHome = app.bootstrap?.state_directory ?? null;
  const projectId = data.project.id;
  const root = node("section", {
    className: "panel role-matrix-panel",
    id: "role-matrix-panel",
    tabindex: "-1",
  });

  let generation = 0;
  let snapshot = null;
  let activeTemplate = "";
  let preview = null;
  let busy = false;
  let errorMessage = "";
  let unsupported = false;
  const drafts = new Map();

  const isCurrentScope = (expectedGen = generation) =>
    root.isConnected &&
    app.data === data &&
    app.project === projectId &&
    (app.bootstrap?.state_directory ?? null) === controlHome &&
    expectedGen === generation;

  function visibleRoles() {
    if (!snapshot || !Array.isArray(snapshot.roles)) return [];
    if (!activeTemplate) return snapshot.roles;
    return snapshot.roles.filter(
      (item) => Array.isArray(item.templates) && item.templates.includes(activeTemplate),
    );
  }

  function resetDraftsFromSnapshot() {
    drafts.clear();
    if (!snapshot || !Array.isArray(snapshot.roles)) return;
    for (const item of snapshot.roles) {
      drafts.set(item.role, { ...(item.binding || {}) });
    }
    preview = null;
    errorMessage = "";
  }

  function invalidatePreview() {
    preview = null;
    errorMessage = "";
  }

  function hasLocalChanges() {
    return visibleRoles().some((item) => !bindingsEqual(item.binding, drafts.get(item.role)));
  }

  function applyToolOverride(tool, modelValue, effortValue) {
    if (!snapshot) return;
    const catalog = snapshot.model_catalog || app.bootstrap?.model_catalog || {};
    let touched = 0;
    for (const roleItem of visibleRoles()) {
      const current = drafts.get(roleItem.role) || roleItem.binding || {};
      if (current.tool !== tool) continue;
      const nextBinding = normalizeRoleBinding({
        originalBinding: roleItem.binding,
        nextTool: tool,
        model: modelValue,
        effort: effortValue,
        modelCatalog: catalog,
        preserveOtherFields: true,
        allowModel: supportsModelField(app.bootstrap?.tools, roleItem.role, tool, catalog),
      });
      drafts.set(roleItem.role, nextBinding);
      touched += 1;
    }
    if (touched > 0) {
      invalidatePreview();
      render();
      notify(`已将 ${tool} 的模型配置填充到 ${touched} 个角色（请预览并确认后生效）`);
    }
  }

  async function loadMatrix() {
    const seq = ++generation;
    busy = true;
    errorMessage = "";
    unsupported = false;
    render();
    try {
      const result = await api(`${base}/role-bindings`);
      if (!isCurrentScope(seq)) return;
      snapshot = result;
      busy = false;
      resetDraftsFromSnapshot();
      render();
    } catch (error) {
      if (!isCurrentScope(seq)) return;
      busy = false;
      if (error?.status === 404) {
        unsupported = true;
        errorMessage = "";
      } else {
        errorMessage = error?.message || "无法读取角色绑定矩阵";
      }
      render();
    }
  }

  function isPreviewApplicable() {
    return Boolean(
      snapshot &&
        preview &&
        preview.changed_count > 0 &&
        preview.expected_revision === snapshot.project.revision &&
        typeof preview.preview_sha256 === "string" &&
        SHA256_HEX_RE.test(preview.preview_sha256) &&
        preview.resolved_bindings &&
        typeof preview.resolved_bindings === "object",
    );
  }

  async function runPreview() {
    if (!snapshot || busy) return;
    const roles = visibleRoles();
    if (!roles.length) return;
    const seq = ++generation;
    busy = true;
    errorMessage = "";
    preview = null;
    render();
    try {
      const payload = buildPreviewPayload({
        revision: snapshot.project.revision,
        activeTemplate,
        visibleRoles: roles,
        drafts,
      });
      const result = await api(`${base}/role-bindings/preview`, payload, "POST");
      if (!isCurrentScope(seq)) return;
      if (
        !result ||
        typeof result !== "object" ||
        result.expected_revision !== snapshot.project.revision ||
        typeof result.preview_sha256 !== "string" ||
        !SHA256_HEX_RE.test(result.preview_sha256) ||
        !result.resolved_bindings ||
        typeof result.resolved_bindings !== "object"
      ) {
        preview = null;
        errorMessage = "服务端预览回执与当前项目修订不一致，请刷新后重试。";
      } else {
        preview = result;
      }
      busy = false;
      render();
    } catch (error) {
      if (!isCurrentScope(seq)) return;
      busy = false;
      preview = null;
      errorMessage = error?.message || "预览角色绑定变更失败";
      render();
    }
  }

  async function confirmApply() {
    if (!isPreviewApplicable() || busy) return;
    const seq = ++generation;
    busy = true;
    errorMessage = "";
    render();
    try {
      const result = await api(
        `${base}/role-bindings`,
        {
          revision: preview.expected_revision,
          bindings: preview.resolved_bindings,
          preview_sha256: preview.preview_sha256,
        },
        "PUT",
      );
      if (!isCurrentScope(seq)) return;
      const count = Array.isArray(result?.updated_roles) ? result.updated_roles.length : preview.changed_count;
      const nextRev = result?.project?.revision ?? preview.expected_revision + 1;
      notify(`已原子更新 ${count} 个角色绑定（项目修订 ${nextRev}）`);
      preview = null;
      await refresh(projectId);
      if (isCurrentScope(seq)) {
        busy = false;
        render();
      }
    } catch (error) {
      if (!isCurrentScope(seq)) return;
      busy = false;
      preview = null;
      errorMessage = error?.message || "应用角色绑定失败";
      render();
    }
  }

  function renderHeader() {
    return node(
      "div",
      { className: "role-matrix-header" },
      node(
        "div",
        {},
        node(
          "div",
          { className: "role-matrix-title-row" },
          node("h2", {}, "角色后端与模型路由矩阵"),
          snapshot ? badge(`项目修订 ${snapshot.project.revision}`, "gray") : null,
          node(
            "span",
            {
              className: "badge amber",
              hidden: !hasLocalChanges(),
              "data-role-matrix-dirty-badge": "1",
            },
            "草稿待预览",
          ),
        ),
        node(
          "p",
          {},
          "按模板筛选 Agent 角色，按后端批量调整或逐角色指定后端、模型与推理强度。所有修改均需先预览差异并携带修订号显式确认，绝不静默切换模型。",
        ),
      ),
      row(
        button(
          "重置草稿",
          () => {
            resetDraftsFromSnapshot();
            render();
          },
          "secondary",
          {
            disabled: busy || !snapshot || (!hasLocalChanges() && !preview),
            "data-role-matrix-reset": "1",
          },
        ),
        button("刷新", () => loadMatrix(), "secondary", { disabled: busy }),
      ),
    );
  }

  function renderTemplateFilters() {
    const templates = Array.isArray(snapshot?.templates) ? snapshot.templates : [];
    const options = [["", `全部角色 (${snapshot.roles.length})`], ...templates.map((item) => [item, item])];
    return node(
      "div",
      { className: "role-matrix-filters", role: "group", "aria-label": "按模板筛选角色" },
      node("span", { className: "role-matrix-section-label" }, "模板范围"),
      ...options.map(([value, label]) =>
        button(
          label,
          () => {
            if (activeTemplate === value) return;
            activeTemplate = value;
            invalidatePreview();
            render();
          },
          activeTemplate === value ? "primary role-matrix-pill" : "secondary role-matrix-pill",
          {
            disabled: busy,
            "aria-pressed": String(activeTemplate === value),
            "data-template-filter": value || "all",
          },
        ),
      ),
    );
  }

  function renderToolBatchBar() {
    const roles = visibleRoles();
    const catalog = snapshot?.model_catalog || app.bootstrap?.model_catalog || {};
    const bootstrapTools = app.bootstrap?.tools || {};
    const activeTools = [...new Set(roles.map((item) => (drafts.get(item.role) || item.binding)?.tool).filter(Boolean))];
    const editableTools = activeTools.filter((tool) => {
      const meta = getToolMeta(catalog, tool);
      return roles.some(
        (item) =>
          item.compatible_tools?.includes(tool) &&
          isMatrixEditableTool(bootstrapTools, item.role, tool) &&
          (supportsModelField(bootstrapTools, item.role, tool, catalog) || Boolean(meta.effort_field)),
      );
    });
    if (!editableTools.length) return null;

    return node(
      "div",
      { className: "role-matrix-batch-bar" },
      node("div", { className: "role-matrix-section-label" }, "按后端批量填充模型与推理强度"),
      node(
        "div",
        { className: "role-matrix-batch-rows" },
        ...editableTools.map((tool) => {
          const meta = getToolMeta(catalog, tool);
          const matchingRoles = roles.filter((item) => (drafts.get(item.role) || item.binding)?.tool === tool);
          const toolSupportsModel = matchingRoles.some((item) =>
            supportsModelField(bootstrapTools, item.role, tool, catalog),
          );
          const listId = safeDomId("rm-batch-models", tool);
          const matchingDrafts = matchingRoles.map((item) => drafts.get(item.role) || item.binding);
          const firstModel = matchingDrafts[0]?.model || "";
          const sharedModel = matchingDrafts.every((binding) => (binding?.model || "") === firstModel)
            ? firstModel
            : "";
          const firstEffort = readBindingEffort(matchingDrafts[0], catalog);
          const sharedEffort = matchingDrafts.every((binding) => readBindingEffort(binding, catalog) === firstEffort)
            ? firstEffort
            : "";

          const modelInput = toolSupportsModel
            ? node("input", {
                type: "text",
                value: sharedModel,
                placeholder: "模型 ID（留空采用默认）",
                disabled: busy,
                "aria-label": `${tool} 批量模型 ID`,
                ...(meta.suggested_models.length ? { list: listId } : {}),
              })
            : null;
          const datalist =
            toolSupportsModel && meta.suggested_models.length
              ? node(
                  "datalist",
                  { id: listId },
                  ...meta.suggested_models.map((item) => node("option", { value: item })),
                )
              : null;
          const effortSelect = meta.effort_field
            ? node(
                "select",
                {
                  disabled: busy,
                  "aria-label": `${tool} 批量推理强度`,
                  value: sharedEffort,
                },
                node("option", { value: "", selected: !sharedEffort }, "默认强度"),
                ...meta.effort_choices.map((choice) =>
                  node("option", { value: choice, selected: sharedEffort === choice }, choice),
                ),
              )
            : null;

          return node(
            "div",
            { className: "role-matrix-batch-row", "data-batch-tool": tool },
            node(
              "span",
              { className: "role-matrix-tool-tag" },
              node("strong", {}, tool),
              meta.provider_family ? badge(meta.provider_family, "gray") : null,
            ),
            modelInput,
            datalist,
            effortSelect,
            button(
              `应用到 ${matchingDrafts.length} 个角色`,
              () => applyToolOverride(tool, modelInput ? modelInput.value : "", effortSelect ? effortSelect.value : ""),
              "secondary",
              { disabled: busy },
            ),
          );
        }),
      ),
    );
  }

  function renderRoleTable() {
    const roles = visibleRoles();
    if (!roles.length) return empty("当前模板范围没有可配置的 Agent 角色。");
    const catalog = snapshot?.model_catalog || app.bootstrap?.model_catalog || {};
    const bootstrapTools = app.bootstrap?.tools || {};

    return table(
      ["角色 / 模板", "当前生效绑定", "目标后端", "目标模型 ID（支持自定义）", "推理强度"],
      roles.map((roleItem) => {
        const currentBinding = roleItem.binding || {};
        const draft = drafts.get(roleItem.role) || { ...currentBinding };
        const dirty = !bindingsEqual(currentBinding, draft);
        const compatible = Array.isArray(roleItem.compatible_tools) && roleItem.compatible_tools.length
          ? roleItem.compatible_tools
          : [draft.tool].filter(Boolean);
        const toolOptions = compatible.includes(draft.tool) ? compatible : [draft.tool, ...compatible];
        const meta = getToolMeta(catalog, draft.tool);
        const currentEffort = readBindingEffort(draft, catalog);
        const listId = safeDomId("rm-role-models", roleItem.role);
        const editableCurrent = isMatrixEditableTool(bootstrapTools, roleItem.role, draft.tool);

        const toolSelect = node(
          "select",
          {
            disabled: busy,
            "aria-label": `${roleItem.role} 目标后端`,
            "data-role-tool": roleItem.role,
            value: draft.tool || "",
            onchange: (event) => {
              const nextTool = event.target.value;
              const nextMeta = getToolMeta(catalog, nextTool);
              const nextAllowsModel = supportsModelField(bootstrapTools, roleItem.role, nextTool, catalog);
              const nextBinding = normalizeRoleBinding({
                originalBinding: roleItem.binding,
                nextTool,
                model: nextAllowsModel && nextTool === roleItem.binding?.tool ? (roleItem.binding.model ?? "") : "",
                effort:
                  nextTool === roleItem.binding?.tool && nextMeta.effort_field
                    ? (roleItem.binding[nextMeta.effort_field] ?? "")
                    : "",
                modelCatalog: catalog,
                preserveOtherFields: true,
                allowModel: nextAllowsModel,
              });
              drafts.set(roleItem.role, nextBinding);
              invalidatePreview();
              render();
            },
          },
          ...toolOptions.map((toolName) => {
            const canEdit = isMatrixEditableTool(bootstrapTools, roleItem.role, toolName);
            const isAlreadySelected = toolName === draft.tool;
            return node(
              "option",
              {
                value: toolName,
                selected: isAlreadySelected,
                disabled: !canEdit && !isAlreadySelected,
              },
              canEdit ? toolName : `${toolName}（需单角色卡片配置）`,
            );
          }),
        );

        const modelAllowed = supportsModelField(bootstrapTools, roleItem.role, draft.tool, catalog);
        const modelRequired = modelAllowed && requiresModelField(bootstrapTools, roleItem.role, draft.tool);
        const modelInput = !editableCurrent
          ? node("span", { className: "muted" }, "沿用当前工具扩展配置")
          : !modelAllowed
            ? node("span", { className: "muted", "data-role-model-unsupported": roleItem.role }, "使用该后端原生配置")
            : node("input", {
                type: "text",
                value: draft.model ?? "",
                placeholder: modelRequired ? "必填模型 ID" : "留空采用工具默认",
                disabled: busy,
                "aria-label": `${roleItem.role} 模型 ID`,
                "data-role-model": roleItem.role,
                ...(meta.suggested_models.length ? { list: listId } : {}),
                oninput: (event) => {
                  const nextBinding = normalizeRoleBinding({
                    originalBinding: roleItem.binding,
                    nextTool: draft.tool,
                    model: event.target.value,
                    effort: readBindingEffort(drafts.get(roleItem.role) || draft, catalog),
                    modelCatalog: catalog,
                    preserveOtherFields: true,
                    allowModel: true,
                  });
                  drafts.set(roleItem.role, nextBinding);
                  invalidatePreview();
                  updateInlineAfterEdit(roleItem.role);
                },
              });

        const datalist =
          editableCurrent && modelAllowed && meta.suggested_models.length
            ? node(
                "datalist",
                { id: listId },
                ...meta.suggested_models.map((item) => node("option", { value: item })),
              )
            : null;

        const effortControl =
          editableCurrent && meta.effort_field
            ? node(
                "select",
                {
                  disabled: busy,
                  "aria-label": `${roleItem.role} 推理强度`,
                  "data-role-effort": roleItem.role,
                  value: currentEffort,
                  onchange: (event) => {
                    const latest = drafts.get(roleItem.role) || draft;
                    const nextBinding = normalizeRoleBinding({
                      originalBinding: roleItem.binding,
                      nextTool: latest.tool,
                      model: latest.model ?? "",
                      effort: event.target.value,
                      modelCatalog: catalog,
                      preserveOtherFields: true,
                      allowModel: modelAllowed,
                    });
                    drafts.set(roleItem.role, nextBinding);
                    invalidatePreview();
                    render();
                  },
                },
                node("option", { value: "", selected: !currentEffort }, "默认"),
                ...meta.effort_choices.map((choice) =>
                  node("option", { value: choice, selected: currentEffort === choice }, choice),
                ),
              )
            : node("span", { className: "muted" }, "—");

        const templateTags = Array.isArray(roleItem.templates)
          ? node(
              "div",
              { className: "role-matrix-tags" },
              ...roleItem.templates.map((tpl) => node("span", { className: "role-matrix-tag" }, tpl)),
            )
          : null;

        return [
          node(
            "div",
            { className: "role-matrix-role-cell" },
            node(
              "div",
              { className: "role-matrix-role-head" },
              node("span", { className: "role-matrix-icon" }, roleItem.icon || "◈"),
              node("strong", {}, roleItem.title || roleItem.role),
              node("code", {}, roleItem.role),
              node(
                "span",
                {
                  className: "badge amber",
                  hidden: !dirty,
                  "data-role-dirty-badge": roleItem.role,
                },
                "已修改",
              ),
            ),
            templateTags,
          ),
          node(
            "div",
            { className: "role-matrix-current-cell" },
            node("div", { className: "mono" }, summarizeBinding(currentBinding)),
            roleItem.validation && roleItem.validation.valid === false ? badge("配置需修正", "red") : null,
          ),
          toolSelect,
          node("div", { className: "role-matrix-model-cell" }, modelInput, datalist),
          effortControl,
        ];
      }),
    );
  }

  function updateInlineAfterEdit(editedRole) {
    const previewSlot = $("[data-role-matrix-preview-slot]", root);
    if (previewSlot) previewSlot.replaceChildren();
    const errorSlot = $("[data-role-matrix-error-slot]", root);
    if (errorSlot) errorSlot.replaceChildren();
    const dirtyBadge = $("[data-role-matrix-dirty-badge]", root);
    if (dirtyBadge) dirtyBadge.hidden = !hasLocalChanges();
    const resetBtn = $("[data-role-matrix-reset]", root);
    if (resetBtn) resetBtn.disabled = busy || !snapshot || (!hasLocalChanges() && !preview);
    if (editedRole && snapshot) {
      const roleItem = snapshot.roles.find((item) => item.role === editedRole);
      const rowBadge = [...root.querySelectorAll("[data-role-dirty-badge]")].find(
        (el) => el.getAttribute("data-role-dirty-badge") === editedRole,
      );
      if (roleItem && rowBadge) {
        rowBadge.hidden = bindingsEqual(roleItem.binding, drafts.get(editedRole));
      }
    }
    const previewBtn = $("[data-role-matrix-preview]", root);
    if (previewBtn) previewBtn.disabled = busy || !snapshot || !visibleRoles().length;
    const applyBtn = $("[data-role-matrix-apply]", root);
    if (applyBtn) {
      applyBtn.disabled = busy || !isPreviewApplicable();
      applyBtn.textContent = isPreviewApplicable()
        ? `确认应用（${preview.changed_count} 项 · 修订 ${preview.expected_revision}）`
        : "确认应用（请先预览）";
    }
  }

  function renderPreviewPanel() {
    if (!preview) return null;
    const changes = Array.isArray(preview.changes) ? preview.changes : [];
    const changedRows = changes.filter((item) => item.changed);
    const shortDigest = typeof preview.preview_sha256 === "string" ? preview.preview_sha256.slice(0, 12) : "—";
    return panel(
      `变更预览 · ${preview.changed_count} 项待写入`,
      `校验基于项目修订 ${preview.expected_revision} · 摘要 ${shortDigest}。确认后将原子写入并递增项目修订，不影响已冻结的运行中任务。`,
      changedRows.length
        ? table(
            ["角色", "原绑定", "新绑定"],
            changedRows.map((item) => [
              node("code", {}, item.role),
              node("span", { className: "mono" }, summarizeBinding(item.before)),
              node("span", { className: "mono role-matrix-after" }, summarizeBinding(item.after)),
            ]),
          )
        : empty("当前目标配置与项目已保存绑定一致，无需写入。"),
    );
  }

  function render() {
    const children = [renderHeader()];
    if (unsupported) {
      children.push(
        empty("当前服务端尚未挂载 /api/projects/{id}/role-bindings 批量路由接口；请使用下方各角色卡片单独配置。"),
      );
      root.replaceChildren(...children);
      return;
    }
    if (!snapshot) {
      children.push(
        errorMessage
          ? node(
              "div",
              { className: "role-matrix-error", role: "alert" },
              node("p", {}, errorMessage),
              row(button("重试读取", () => loadMatrix(), "secondary")),
            )
          : empty("正在读取角色后端与模型目录…"),
      );
      root.replaceChildren(...children);
      return;
    }

    const errorNode = errorMessage
      ? node(
          "div",
          { className: "role-matrix-error", role: "alert" },
          node("p", {}, errorMessage),
          row(button("刷新最新项目修订", () => refresh(projectId), "secondary", { disabled: busy })),
        )
      : null;

    children.push(
      renderTemplateFilters(),
      renderToolBatchBar(),
      renderRoleTable(),
      node("div", { "data-role-matrix-error-slot": "1" }, errorNode),
      row(
        button("预览变更（零写入）", () => runPreview(), "secondary", {
          disabled: busy || !visibleRoles().length,
          "data-role-matrix-preview": "1",
        }),
        button(
          isPreviewApplicable()
            ? `确认应用（${preview.changed_count} 项 · 修订 ${preview.expected_revision}）`
            : "确认应用（请先预览）",
          () => confirmApply(),
          "primary",
          {
            disabled: busy || !isPreviewApplicable(),
            "data-role-matrix-apply": "1",
          },
        ),
      ),
      node("div", { "data-role-matrix-preview-slot": "1" }, renderPreviewPanel()),
    );

    root.replaceChildren(...children);
  }

  loadMatrix();
  return root;
}
