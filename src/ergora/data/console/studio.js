// Ergora Obsidian Studio shell: Activity Rail, Cmd/Ctrl+K Palette, Slide-over Drawer,
// and graph goal display.
// All dynamic text enters the DOM exclusively through Text nodes (never innerHTML).
import { api } from "./api.js";
import { $, node, button, pre, badge, row, field, notify } from "./ui.js";
import { app } from "./state.js";

const ZONE_TABS = {
  workspace: ["overview", "tools", "memory", "research"],
  delivery: ["issues", "autopilot"],
  training: ["skills", "retrospectives"],
  definitions: ["definitions"],
};

const TAB_LABELS = {
  overview: ["◈", "项目总览", "workspace"],
  tools: ["⌘", "工具绑定", "workspace"],
  memory: ["▤", "长期记忆", "workspace"],
  research: ["◎", "资料观察", "workspace"],
  issues: ["▧", "工单来源", "delivery"],
  autopilot: ["✦", "Autopilot 自动驾驶", "delivery"],
  skills: ["◇", "Skill 演进", "training"],
  retrospectives: ["↻", "复盘改进", "training"],
  definitions: ["⋈", "Agent 与组合库", "definitions"],
};

const FALLBACK_KEYBINDINGS = [
  { action: "command_palette", keys: "Ctrl+K / Cmd+K", description: "打开命令与快捷跳转面板" },
  { action: "close_overlay", keys: "Esc", description: "关闭抽屉或命令面板" },
  { action: "refresh_workspace", keys: "Alt+R", description: "刷新当前工作空间状态" },
  { action: "toggle_theme", keys: "Alt+T", description: "切换 Obsidian 暗色 / 亮色主题" },
  { action: "goal_drawer", keys: "Alt+G", description: "打开监管者 Goal Mode 面板" },
];

const SAFE_SVG_ASSET_RE = /^\/assets\/[A-Za-z0-9._-]+\.svg$/;

let callbacks = { refresh: null, render: null, helpDialog: null, projectDialog: null };
let paletteItems = [];
let paletteIndex = 0;
let cachedKeybindings = null;
let activeDrawer = null;
let lastDrawerTrigger = null;
let goalSnapshot = null;

const prefersReducedMotion = () =>
  typeof window.matchMedia === "function" &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

function isComposingEvent(event) {
  return Boolean(event?.isComposing || event?.keyCode === 229);
}

function isEditableTarget(target) {
  if (!target || typeof target !== "object") return false;
  if (target.isContentEditable) return true;
  if (typeof target.closest === "function") {
    return Boolean(
      target.closest("input, textarea, select, [contenteditable=''], [contenteditable='true']"),
    );
  }
  const tag = String(target.tagName || "").toLowerCase();
  return tag === "input" || tag === "textarea" || tag === "select";
}

function isPrimaryDialogOpen() {
  return Boolean($("#dialog")?.open);
}

export function currentTheme() {
  return document.documentElement.dataset.theme === "light" ? "light" : "obsidian";
}

export function applyTheme(theme, { persist = true, notifyRender = false } = {}) {
  const next = theme === "light" ? "light" : "obsidian";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try {
      localStorage.setItem("ergora-theme", next);
    } catch {
      // Ignore storage quota or private-mode errors.
    }
  }
  const label = next === "obsidian" ? "切换为亮色对比主题" : "切换为 Obsidian 暗色主题";
  for (const selector of ["#theme-toggle", "#rail-theme-btn"]) {
    const el = $(selector);
    if (el) el.title = label;
  }
  if (notifyRender && callbacks.render) callbacks.render();
}

export function openDrawer({ title, subtitle = "", content, kind = "custom" }) {
  const drawer = $("#drawer");
  const backdrop = $("#drawer-backdrop");
  if (!drawer || !backdrop) return;
  if (drawer.hidden && document.activeElement instanceof HTMLElement) {
    const ownerDialog =
      typeof document.activeElement.closest === "function"
        ? document.activeElement.closest("dialog")
        : null;
    lastDrawerTrigger = ownerDialog && !ownerDialog.open ? null : document.activeElement;
  }
  activeDrawer = kind;
  $("#drawer-title").textContent = title;
  $("#drawer-subtitle").textContent = subtitle;
  const body = $("#drawer-body");
  body.replaceChildren(...(Array.isArray(content) ? content : [content]).filter(Boolean));
  backdrop.hidden = false;
  drawer.hidden = false;
  $("#drawer-close")?.focus();
}

export function closeDrawer() {
  const drawer = $("#drawer");
  const backdrop = $("#drawer-backdrop");
  const wasOpen = Boolean(drawer && !drawer.hidden);
  if (drawer) drawer.hidden = true;
  if (backdrop) backdrop.hidden = true;
  activeDrawer = null;
  if (wasOpen && lastDrawerTrigger && lastDrawerTrigger.isConnected) {
    lastDrawerTrigger.focus();
  }
  lastDrawerTrigger = null;
}

async function hydrateOptionalUiAssets() {
  const brandImg = $("#brand-icon-img");
  if (brandImg && !prefersReducedMotion()) {
    try {
      const brand = await api("/api/ui/brand");
      const animatedUrl = brand?.assets?.animated_icon_url;
      if (
        typeof animatedUrl === "string" &&
        SAFE_SVG_ASSET_RE.test(animatedUrl) &&
        animatedUrl !== "/assets/favicon.svg"
      ) {
        brandImg.dataset.upgraded = "1";
        brandImg.hidden = false;
        const fallback = brandImg.parentElement?.querySelector(".brand-fallback");
        if (fallback) fallback.hidden = true;
        brandImg.src = animatedUrl;
      }
    } catch {
      // /api/ui/brand is optional; keep static /assets/favicon.svg.
    }
  }
  try {
    const kb = await api("/api/ui/keybindings");
    if (kb && typeof kb === "object") cachedKeybindings = kb;
  } catch {
    cachedKeybindings = null;
  }
}

function goalScopeIsCurrent(project, controlHome) {
  return app.project === project && app.bootstrap?.state_directory === controlHome;
}

function updateGoalHudPill() {
  const pill = $("#goal-hud-btn");
  const label = $("#goal-hud-label");
  if (!pill || !label) return;
  const snapshot = goalSnapshot;
  const observed = snapshot && goalScopeIsCurrent(snapshot.project, snapshot.controlHome)
    ? snapshot.response : null;
  pill.classList.toggle("active", observed?.status === "completed");
  label.textContent = observed ? `Goal Mode · ${observed.status}` : "Goal Mode · 只读";
  pill.title = observed ? `Run ${observed.run_id}` : "按运行标识读取目标";
}

export function invalidateGoalStatus() {
  goalSnapshot = null;
  updateGoalHudPill();
  if (activeDrawer === "goal") closeDrawer();
}

function goalReadback(response) {
  const fields = [
    ["运行状态", response.status], ["Run ID", response.run_id], ["轮次", response.round],
    ["冻结项目修订", response.project_revision], ["清单摘要", response.manifest_digest],
    ["停止原因", response.stop_reason], ["待决节点", response.pending_decision?.node],
  ];
  return [
    node("h3", {}, response.initial_context?.goal || response.workflow?.id),
    node("dl", { className: "task-facts" }, fields.filter(([, value]) => value)
      .flatMap(([label, value]) => [node("dt", {}, label), node("dd", {}, value)])),
  ];
}

function openGoalDrawer() {
  const project = app.project;
  const controlHome = app.bootstrap?.state_directory;
  const previous = goalScopeIsCurrent(goalSnapshot?.project, goalSnapshot?.controlHome)
    ? goalSnapshot : null;
  const result = node("div", { className: "goal-card", "aria-live": "polite" },
    previous ? goalReadback(previous.response) : null);
  result.hidden = !previous;
  const runField = field("运行标识", "run", previous?.response.run_id || "", "text", {
    required: true, pattern: "[A-Za-z0-9][A-Za-z0-9_\\-]{0,63}", maxlength: 64, autocomplete: "off",
  });
  let selection = 0;
  const clear = () => {
    selection++;
    goalSnapshot = null;
    updateGoalHudPill();
    result.hidden = true;
    result.replaceChildren();
  };
  const active = () => activeDrawer === "goal" && !$("#drawer")?.hidden &&
    result.isConnected && goalScopeIsCurrent(project, controlHome);
  const read = async (event) => {
    event.preventDefault();
    if (!active()) return;
    const runId = new FormData(event.currentTarget).get("run");
    clear();
    const request = selection;
    result.hidden = false;
    result.textContent = "正在读取原运行…";
    const url = `/api/autopilot/runs/${encodeURIComponent(runId)}`;
    try {
      const response = await api(url);
      if (!active() || request !== selection) return;
      if (response?.project !== project || response.run_id !== runId || !response.status)
        throw new Error("返回的目标与所选运行 不匹配");
      result.replaceChildren(...goalReadback(response));
      goalSnapshot = { project, controlHome, response };
      updateGoalHudPill();
    } catch (error) {
      if (active() && request === selection)
        result.textContent = `无法读取目标 · ${error.status ? `HTTP ${error.status} · ` : ""}${error.message}`;
    }
  };
  openDrawer({
    title: "监管者 Goal Mode",
    subtitle: project || "未选择项目",
    content: project && controlHome ? [
      node("form", { onsubmit: read, oninput: clear }, runField,
        row(node("button", { className: "primary", type: "submit" }, `读取 ${project} 的目标`))),
      result,
    ] : node("p", {}, "选择项目后可读取 运行目标。"),
    kind: "goal",
  });
}

function buildPaletteEntries() {
  const entries = [];
  for (const [tab, [icon, title, zone]] of Object.entries(TAB_LABELS)) {
    entries.push({
      icon,
      title: `跳转到：${title}`,
      meta: `${zone} · ${tab}`,
      keywords: `${tab} ${title} ${zone}`,
      run: () => {
        app.tab = tab;
        callbacks.render?.();
      },
    });
  }
  const projects = app.bootstrap?.projects || [];
  for (const project of projects) {
    entries.push({
      icon: "▤",
      title: `切换项目：${project.id}`,
      meta: project.id === app.project ? "当前项目" : "项目",
      keywords: `project 项目 ${project.id}`,
      run: () => {
        const select = $("#project-select");
        if (select) {
          select.value = project.id;
          select.dispatchEvent(new Event("change"));
        }
      },
    });
  }
  entries.push(
    {
      icon: "◎",
      title: "打开监管者 Goal Mode 抽屉",
      meta: "Alt+G",
      keywords: "goal mode 监管者 目标模式",
      run: openGoalDrawer,
    },
    {
      icon: "↻",
      title: "刷新工作空间状态",
      meta: "Alt+R",
      keywords: "refresh 刷新 reload",
      run: () =>
        callbacks.refresh?.()
          .then(() => notify("已读取最新状态"))
          .catch((error) => notify(error.message, true)),
    },
    {
      icon: "◐",
      title: currentTheme() === "obsidian" ? "切换为亮色对比主题" : "切换为 Obsidian 暗色主题",
      meta: "Alt+T",
      keywords: "theme dark light obsidian 暗色 亮色 主题",
      run: () => applyTheme(currentTheme() === "obsidian" ? "light" : "obsidian", { notifyRender: true }),
    },
    {
      icon: "✦",
      title: "打开 Autopilot 仪表盘与监管者对话",
      meta: "delivery · autopilot",
      keywords: "autopilot supervisor checkpoint approve chat 自动驾驶 监管者 检查点 审批 对话",
      run: () => {
        app.tab = "autopilot";
        callbacks.render?.();
      },
    },
    {
      icon: "⇄",
      title: "切换角色后端与模型矩阵",
      meta: "tools · routing",
      keywords: "model backend routing profile matrix gemini claude codex 切换 模型 后端 矩阵 路由",
      run: () => {
        app.tab = "tools";
        callbacks.render?.();
        const matrix = $("#role-matrix-panel");
        if (matrix) {
          if (typeof matrix.scrollIntoView === "function") matrix.scrollIntoView({ block: "start" });
          if (typeof matrix.focus === "function") matrix.focus();
        }
      },
    },
    {
      icon: "＋",
      title: "注册新项目",
      meta: "project",
      keywords: "new add project 注册 新建项目",
      run: () => callbacks.projectDialog?.(callbacks.refresh),
    },
    {
      icon: "?",
      title: "查看快捷键与使用指南",
      meta: "help",
      keywords: "help shortcuts keybindings 快捷键 指南",
      run: openShortcutsDrawer,
    },
  );
  return entries;
}

function formatKeyChord(keys) {
  if (Array.isArray(keys)) return keys.map((item) => String(item)).join(" / ");
  if (keys && typeof keys === "object") {
    if (keys.keys !== undefined) return formatKeyChord(keys.keys);
    return JSON.stringify(keys);
  }
  return String(keys ?? "");
}

function openShortcutsDrawer() {
  const rows = [];
  const rawBindings = cachedKeybindings?.bindings;
  if (Array.isArray(rawBindings)) {
    for (const item of rawBindings) {
      if (!item || typeof item !== "object") continue;
      const action = String(item.action || "action");
      const description = String(item.description || action);
      const meta = [action];
      if (item.scope) meta.push(String(item.scope));
      if (item.source && item.source !== "default") meta.push(String(item.source));
      rows.push(
        node(
          "div",
          { className: "list-item row-between" },
          node(
            "div",
            {},
            node("strong", {}, description),
            node("small", { className: "muted" }, ` · ${meta.join(" · ")}`),
          ),
          node("kbd", {}, formatKeyChord(item.keys)),
        ),
      );
    }
  } else if (rawBindings && typeof rawBindings === "object") {
    for (const [action, raw] of Object.entries(rawBindings)) {
      const description =
        raw && typeof raw === "object" && raw.description ? String(raw.description) : "";
      rows.push(
        node(
          "div",
          { className: "list-item row-between" },
          description
            ? node(
                "div",
                {},
                node("strong", {}, description),
                node("small", { className: "muted" }, ` · ${action}`),
              )
            : node("span", { className: "mono" }, action),
          node("kbd", {}, formatKeyChord(raw)),
        ),
      );
    }
  }
  const usingServerBindings = rows.length > 0;
  if (!usingServerBindings) {
    for (const item of FALLBACK_KEYBINDINGS) {
      rows.push(
        node(
          "div",
          { className: "list-item row-between" },
          node(
            "div",
            {},
            node("strong", {}, item.description),
            node("small", { className: "muted" }, ` · ${item.action}`),
          ),
          node("kbd", {}, item.keys),
        ),
      );
    }
  }
  openDrawer({
    title: "快捷键与控制台说明",
    subtitle: usingServerBindings ? "来源：/api/ui/keybindings" : "本地内置默认键位",
    content: [
      node("div", { className: "goal-card" }, ...rows),
      row(
        button(
          "打开完整使用指南",
          () => {
            closeDrawer();
            callbacks.helpDialog?.();
          },
          "secondary",
        ),
      ),
    ],
    kind: "shortcuts",
  });
}

function renderPaletteList() {
  const input = $("#command-input");
  const list = $("#command-list");
  if (!input || !list) return;
  const query = input.value.trim().toLowerCase();
  const all = buildPaletteEntries();
  paletteItems = query
    ? all.filter((item) => `${item.title} ${item.keywords} ${item.meta}`.toLowerCase().includes(query))
    : all;
  paletteIndex = Math.max(0, Math.min(paletteIndex, Math.max(0, paletteItems.length - 1)));
  if (!paletteItems.length) {
    list.replaceChildren(node("div", { className: "inline-empty" }, "没有匹配的命令或视图。"));
    return;
  }
  list.replaceChildren(
    ...paletteItems.map((item, idx) =>
      node(
        "button",
        {
          type: "button",
          role: "option",
          className: `palette-item${idx === paletteIndex ? " selected" : ""}`,
          "aria-selected": String(idx === paletteIndex),
          onclick: () => executePaletteItem(idx),
        },
        node(
          "span",
          { className: "palette-item-main" },
          node("span", { className: "palette-item-icon" }, item.icon),
          node("span", {}, item.title),
        ),
        node("span", { className: "palette-item-meta" }, item.meta),
      ),
    ),
  );
}

function executePaletteItem(index) {
  const item = paletteItems[index];
  const dialog = $("#command-palette");
  if (dialog?.open) dialog.close();
  if (item) item.run();
}

export function openCommandPalette() {
  if (isPrimaryDialogOpen()) return;
  const dialog = $("#command-palette");
  const input = $("#command-input");
  if (!dialog || !input) return;
  input.value = "";
  paletteIndex = 0;
  renderPaletteList();
  if (!dialog.open) dialog.showModal();
  input.focus();
}

export function syncStudioNavigation() {
  const activeZone = TAB_LABELS[app.tab]?.[2] || "workspace";
  document.querySelectorAll(".rail-item[data-zone]").forEach((btn) => {
    const active = btn.dataset.zone === activeZone;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  });
}

export function initStudio(hooks) {
  callbacks = { ...callbacks, ...hooks };

  // Default to Obsidian Dark; honor persisted user toggle cleanly.
  let initial = "obsidian";
  try {
    const saved = localStorage.getItem("ergora-theme");
    if (saved === "light" || saved === "obsidian") initial = saved;
  } catch {
    initial = "obsidian";
  }
  applyTheme(initial, { persist: false, notifyRender: false });

  // Safe CSP-compliant fallback for SVG brand icon (never inline onerror, handles pre-init load failures).
  const brandImg = $("#brand-icon-img");
  const handleBrandImageError = () => {
    if (!brandImg) return;
    if (brandImg.dataset.upgraded === "1") {
      brandImg.dataset.upgraded = "0";
      brandImg.src = "/assets/favicon.svg";
    } else {
      brandImg.hidden = true;
      const fallback = brandImg.parentElement?.querySelector(".brand-fallback");
      if (fallback) fallback.hidden = false;
    }
  };
  if (brandImg) {
    brandImg.addEventListener("error", handleBrandImageError);
    if (brandImg.complete && brandImg.naturalWidth === 0) {
      handleBrandImageError();
    }
  }

  // Activity Rail zone jumps.
  document.querySelectorAll(".rail-item[data-zone]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const zone = btn.dataset.zone;
      const tabs = ZONE_TABS[zone] || ["overview"];
      if (!tabs.includes(app.tab)) {
        app.tab = tabs[0];
        callbacks.render?.();
      } else {
        syncStudioNavigation();
      }
    });
  });

  $("#cmd-palette-btn")?.addEventListener("click", openCommandPalette);
  $("#rail-cmd-btn")?.addEventListener("click", openCommandPalette);
  $("#goal-hud-btn")?.addEventListener("click", openGoalDrawer);
  $("#rail-goal-btn")?.addEventListener("click", openGoalDrawer);
  $("#theme-toggle")?.addEventListener("click", () =>
    applyTheme(currentTheme() === "obsidian" ? "light" : "obsidian", { notifyRender: true }),
  );
  $("#rail-theme-btn")?.addEventListener("click", () =>
    applyTheme(currentTheme() === "obsidian" ? "light" : "obsidian", { notifyRender: true }),
  );
  $("#drawer-close")?.addEventListener("click", closeDrawer);
  $("#drawer-backdrop")?.addEventListener("click", closeDrawer);

  // Command palette input & keyboard handling (IME-safe).
  const paletteDialog = $("#command-palette");
  const paletteInput = $("#command-input");
  paletteInput?.addEventListener("input", () => {
    paletteIndex = 0;
    renderPaletteList();
  });
  paletteInput?.addEventListener("keydown", (event) => {
    if (isComposingEvent(event)) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      if (paletteItems.length) {
        paletteIndex = (paletteIndex + 1) % paletteItems.length;
        renderPaletteList();
      }
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (paletteItems.length) {
        paletteIndex = (paletteIndex - 1 + paletteItems.length) % paletteItems.length;
        renderPaletteList();
      }
    } else if (event.key === "Enter") {
      event.preventDefault();
      executePaletteItem(paletteIndex);
    }
  });
  paletteDialog?.addEventListener("click", (event) => {
    if (event.target === paletteDialog) paletteDialog.close();
  });

  // Global keyboard shortcuts (IME-safe, editable-safe, top-layer dialog-safe).
  window.addEventListener("keydown", (event) => {
    if (isComposingEvent(event)) return;
    if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
      if (isPrimaryDialogOpen()) return;
      if (isEditableTarget(event.target) && event.target !== paletteInput) return;
      event.preventDefault();
      if (paletteDialog?.open) paletteDialog.close();
      else openCommandPalette();
      return;
    }
    if (event.key === "Escape") {
      if (isPrimaryDialogOpen() || paletteDialog?.open) return;
      if (!$("#drawer")?.hidden) {
        event.preventDefault();
        closeDrawer();
      }
      return;
    }
    if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      if (isPrimaryDialogOpen() || paletteDialog?.open || isEditableTarget(event.target)) return;
      const key = event.key.toLowerCase();
      if (key === "g") {
        event.preventDefault();
        openGoalDrawer();
      } else if (key === "t") {
        event.preventDefault();
        applyTheme(currentTheme() === "obsidian" ? "light" : "obsidian", { notifyRender: true });
      } else if (key === "r") {
        event.preventDefault();
        callbacks.refresh?.()
          .then(() => notify("已读取最新状态"))
          .catch((error) => notify(error.message, true));
      }
    }
  });

  syncStudioNavigation();
  updateGoalHudPill();
  hydrateOptionalUiAssets();
}
