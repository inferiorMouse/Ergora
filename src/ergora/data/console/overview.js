import { api } from "./api.js";
import { node, button, pre, panel, row, status, modal, table } from "./ui.js";
import { app } from "./state.js";
import { agentDialog, outputPanels } from "./agents.js";

export function overview(data, base, { refresh, render }) {
  const control = app.bootstrap.state_directory;
  const openAgent = button("项目会话 / 运行 Agent", () => agentDialog(data, base, refresh, openAgent), "primary");
  const counts = [
    ["项目记忆", data.memories.length, "有来源的持久记录", "▤"],
    ["活动 Skill", data.skills.active.length, "明确采用的版本", "◇"],
    [
      "待审资料",
      data.research.proposals.filter((item) => item.status === "pending")
        .length,
      "观察结果需要人工核对",
      "◎",
    ],
    ["工具调用", data.agent_runs.length, "最近最多 100 次调用", "⌘"],
  ];
  return [
    node(
      "section",
      { className: "hero" },
      node(
        "div",
        {},
        node("div", { className: "eyebrow" }, "Project workspace"),
        node("h1", {}, "把协作变成可积累的能力"),
        node(
          "p",
          {},
          "为项目组合适合的工具，让记忆带有来源，让改进经过评价，让每次执行留下证据。",
        ),
        button(
          "配置工具 →",
          () => {
            app.tab = "tools";
            render();
          },
          "primary",
        ),
      ),
      node(
        "div",
        { className: "hero-art", "aria-hidden": "true" },
        node("div", { className: "orbit-node" }, "◇"),
        node("div", { className: "orbit-line" }),
        node("div", { className: "orbit-node center" }, "◈"),
        node("div", { className: "orbit-line" }),
        node("div", { className: "orbit-node" }, "◎"),
      ),
    ),
    node(
      "div",
      { className: "stats" },
      counts.map(([label, value, note, icon]) =>
        node(
          "div",
          { className: "stat" },
          node(
            "div",
            { className: "stat-label" },
            label,
            node("span", {}, icon),
          ),
          node("div", { className: "stat-value" }, value),
          node("small", {}, note),
        ),
      ),
    ),
    node(
      "div",
      { className: "grid-two" },
      panel(
        "项目约定",
        null,
        node(
          "div",
          { className: "check-row" },
          node("span", { className: "check-icon" }, "▤"),
          node(
            "div",
            {},
            node("strong", {}, "记忆有来源与修订"),
            node("p", {}, "更正保留历史，删除前需确认。"),
          ),
        ),
        node(
          "div",
          { className: "check-row" },
          node("span", { className: "check-icon" }, "◇"),
          node(
            "div",
            {},
            node("strong", {}, "候选先评价再采用"),
            node("p", {}, "固定评分和保留集，采用及回退都记录理由。"),
          ),
        ),
        node(
          "div",
          { className: "check-row" },
          node("span", { className: "check-icon" }, "⌘"),
          node(
            "div",
            {},
            node("strong", {}, data.project.repo),
            node("p", {}, `项目配置修订 ${data.project.revision}`),
          ),
        ),
      ),
    ),
    panel(
      "最近工具调用",
      "进程成功退出仅代表调用完成，正式验收继续使用已有证据门禁。早期单次调用可查看原记录；会话是否可继续由项目会话目录展示。",
      row(openAgent),
      table(
        ["角色 / 工具", "状态", "开始时间", "记录"],
        data.agent_runs.slice(0, 8).map((item) => [
          node("span", {}, item.role, node("small", {}, item.binding.tool)),
          status(item.status),
          item.started,
          button(
            "查看记录",
            async () => {
              const view = node("div", {}, node("p", {}, "正在读取原调用记录…"));
              modal("工具调用记录", view);
              const current = () => view.isConnected && view.closest("dialog")?.open && app.data === data &&
                app.project === data.project.id && app.bootstrap.state_directory === control;
              try {
                const output = await api(`${base}/agent-runs/${encodeURIComponent(item.id)}/output`);
                if (current()) view.replaceChildren(pre(item), ...outputPanels(output));
              } catch (error) {
                if (current()) view.replaceChildren(pre(item), node("p", {}, error.message));
              }
            },
            "text-button",
          ),
        ]),
      ),
    ),
  ];
}
