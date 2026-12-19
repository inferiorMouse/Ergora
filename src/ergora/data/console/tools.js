import { api } from "./api.js";
import {
  $, node, button, pre, heading, panel, select,
  badge, notify, form, modal,
} from "./ui.js";
import { app, bindingFor } from "./state.js";
import { bindingFields } from "./binding-fields.js";
import { compositionDialog } from "./agents.js";
import { roleMatrixPanel, summarizeBinding } from "./role-matrix.js";

export function toolsView(data, base, { refresh, render }) {
  const diagnostics = node("div", {}, pre(data.tools));
  return [
    heading(
      "为每一层选择工具",
      "工具按项目绑定。检查结果区分本地可用性；认证、服务连接和实际效果需要进一步确认。",
    ),
    roleMatrixPanel(data, base, { refresh }),
    node(
      "div",
      { className: "tools-grid" },
      Object.entries(app.layers).map(([layer, [title, description, icon]]) => {
        const binding = bindingFor(data, layer);
        const resolved = data.configuration.layers[layer];
        const source = { project: "项目绑定", inherited: "继承实现者", default: "默认绑定" }[resolved.source.kind];
        const check = data.tools.checks.find((item) => item.layer === layer);
        const detailSummary =
          binding.model || binding.reasoning_effort || binding.effort
            ? summarizeBinding(binding)
            : "";
        return node(
          "section",
          { className: "panel tool-card" },
          node("div", { className: "tool-icon" }, icon),
          node("h2", {}, title),
          node("p", {}, description),
          node(
            "div",
            { className: "tool-footer" },
            node(
              "div",
              {},
              node("div", { className: "tool-name" }, binding.tool),
              detailSummary ? node("div", { className: "tool-meta mono" }, detailSummary) : null,
              node("div", {}, source),
              badge(
                !resolved.validation.valid
                  ? "配置需修正"
                  : check?.installed === true
                  ? app.agentRoles.includes(layer)
                    ? "本地可用 · 认证待确认"
                    : check.connectivity === "not_checked"
                      ? "组件可用 · 服务待确认"
                      : "本地可用"
                  : check?.supported === false || check?.version === "unsupported_platform"
                    ? "需 WSL2 / Linux"
                  : check?.installed === false
                    ? "尚未安装"
                    : "外部配置待确认",
                !resolved.validation.valid || check?.installed === false ? "amber" : "gray",
              ),
              node("p", {}, `版本：${check?.version || "not_checked"}`),
              node("p", {}, `认证：${check?.authentication || "not_checked"} · 连接：${check?.connectivity || "not_checked"}`),
              node("p", {}, `任务前置条件：${check?.task_availability || "not_checked"}`),
            ),
            button("配置", () => bindingDialog(data, layer, refresh), "text-button", {
              "aria-label": `配置${title}`,
            }),
          ),
        );
      }),
    ),
    panel("检查详情", "已安装、凭据存在、TCP 可达与任务验收分别记录。主动探测共用 5 秒预算，不调用模型。",
      button("主动探测版本、凭据与连接", async () => {
        const result = await api(`/api/projects/${encodeURIComponent(data.project.id)}/doctor`, { timeout: 5 });
        if (app.data !== data || app.project !== data.project.id) return;
        data.tools = result;
        render();
        notify("诊断完成；请查看分项状态与修复指引");
      }), diagnostics),
    panel(`有效绑定 · 修订 ${data.configuration.project.revision}`, "包含每层来源与校验结果；运行使用保存的快照。", pre(data.configuration)),
    panel("冻结的只读叶", "使用已保存的完整 input 明确调用原 Agent；后端选择与模板实现分开。",
      button("调用冻结的只读叶", (event) => compositionDialog(data, base, event.currentTarget))),
  ];
}
function bindingDialog(data, layer, refresh) {
  const current = bindingFor(data, layer);
  const choices = app.bootstrap.tools[layer];
  const choice = select(
    [["", "选择兼容工具"], ...choices.map((item) => [item.tool, item.supported === false ? `${item.tool} · WSL2/Linux` : item.tool])],
    choices.some((item) => item.tool === current.tool) ? current.tool : "",
    "tool",
  );
  choice.required = true;
  const options = node("div");
  let editor;
  function fields() {
    if (!choice.value) {
      editor = null;
      options.replaceChildren(node("p", {}, "请选择可用于这一层的工具，再保存绑定。"));
      return;
    }
    const component = choices.find((item) => item.tool === choice.value);
    const same = choice.value === current.tool ? current : {};
    editor = bindingFields(component, same, {
      projectId: data.project.id,
      modelCatalog: app.bootstrap?.model_catalog || null,
    });
    options.replaceChildren(editor.element);
  }
  choice.addEventListener("change", fields);
  fields();
  modal(
    app.layers[layer][0],
    form(
      [node("label", {}, "选择工具", choice), options],
      "保存绑定",
      async (values, element) => {
        const binding = editor.read();
        await api(
          `/api/projects/${encodeURIComponent(data.project.id)}/bindings/${layer}`,
          { binding, revision: data.project.revision },
          "PUT",
        );
        await refresh(data.project.id);
        if ($("#dialog").contains(element)) $("#dialog").close();
        notify("工具绑定已保存");
      },
    ),
  );
}
