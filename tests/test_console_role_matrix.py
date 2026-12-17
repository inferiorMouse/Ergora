from __future__ import annotations

import json
import re

import pytest
from fixtures.console import CONSOLE_DIR, run_console

from ergora.configuration import bindings
from ergora.operations import tools

FORBIDDEN_DOM_SINK_PATTERNS = (
    r"\.\s*innerHTML\b",
    r"\.\s*outerHTML\b",
    r"\.\s*insertAdjacentHTML\b",
    r"\bdocument\.write\s*\(",
    r"\beval\s*\(",
    r"\bnew\s+Function\b",
)


def _strip_js_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"(?m)(^|[ \t])//[^\n]*", r"\1", text)


def test_role_matrix_static_security_and_css_hygiene():
    files = [
        CONSOLE_DIR / "role-matrix.js",
        CONSOLE_DIR / "tools.js",
        CONSOLE_DIR / "binding-fields.js",
        CONSOLE_DIR / "studio.js",
    ]
    for path in files:
        raw_text = path.read_text(encoding="utf-8")
        code = _strip_js_comments(raw_text)
        for pattern in FORBIDDEN_DOM_SINK_PATTERNS:
            assert not re.search(pattern, code), f"Forbidden DOM sink {pattern!r} found in {path.name}"
        assert not re.search(r"https?://(?:unpkg|cdn\.jsdelivr|cdnjs)\.", raw_text), f"External CDN in {path.name}"

    css_text = (CONSOLE_DIR / "style.css").read_text(encoding="utf-8")
    for class_name in (
        ".badge[hidden]",
        ".role-matrix-panel",
        ".role-matrix-batch-bar",
        ".role-matrix-error",
        ".tool-meta",
    ):
        assert class_name in css_text, f"Missing CSS rule {class_name}"
    assert re.search(r"\.badge\[hidden\]\s*\{[^}]*display:\s*none", css_text), (
        ".badge[hidden] must enforce display: none over .badge { display: inline-block }"
    )
    assert "http://" not in css_text and "https://" not in css_text


_TOOLS = """
const rm = await import('./role-matrix.js');
const catalog = {
  codex: {
    provider_family: 'openai', effort_field: 'reasoning_effort',
    effort_choices: ['low', 'medium', 'high', 'xhigh'],
    suggested_models: ['gpt-5.4', 'gpt-5.4-mini'],
  },
  'claude-code': {
    provider_family: 'anthropic', effort_field: 'effort',
    effort_choices: ['low', 'medium', 'high', 'max'],
    suggested_models: ['claude-sonnet-4-5', 'claude-opus-4-1'],
  },
  'antigravity-cli': {
    provider_family: 'google', effort_field: 'effort',
    effort_choices: ['low', 'medium', 'high'],
    suggested_models: ['gemini-2.5-pro', 'gemini-2.5-flash'],
  },
};

function component(tool, fields = [], required = ['tool']) {
  const configuration = { required };
  if (fields.length) {
    configuration.properties = { tool: { const: tool } };
    for (const field of fields) configuration.properties[field] = { type: 'string' };
  }
  return { tool, configuration };
}
"""


@pytest.mark.parametrize(("original", "edit", "expected"), [
    pytest.param(
        {"tool": "codex", "sandbox": "workspace-write", "reasoning_effort": "low"},
        {"nextTool": "codex", "model": "gpt-5.4", "effort": "high"},
        {"tool": "codex", "sandbox": "workspace-write", "reasoning_effort": "high", "model": "gpt-5.4"},
        id="preserve-sandbox",
    ),
    pytest.param(
        {"tool": "codex", "sandbox": "workspace-write", "reasoning_effort": "high", "model": "gpt-5.4"},
        {"nextTool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "medium"},
        {"tool": "antigravity-cli", "model": "gemini-2.5-pro", "effort": "medium"},
        id="drop-prior-tool-fields",
    ),
    pytest.param(
        {"tool": "claude-code", "model": "claude-opus-4-1", "effort": "max"},
        {"nextTool": "claude-code", "model": "   ", "effort": ""},
        {"tool": "claude-code"},
        id="clear-options",
    ),
    pytest.param(
        {"tool": "deepseek-cli", "executable": "bin/dsh"},
        {"nextTool": "deepseek-cli", "model": "should-be-omitted", "effort": "", "allowModel": False},
        {"tool": "deepseek-cli", "executable": "bin/dsh"},
        id="unsupported-model",
    ),
])
def test_role_matrix_binding_edits(original, edit, expected):
    result = run_console(
        _TOOLS,
        f"const options = {json.dumps(dict(originalBinding=original, **edit))};",
        """
        const binding = rm.normalizeRoleBinding({ ...options, modelCatalog: catalog });
        console.log(JSON.stringify({ binding, summary: rm.summarizeBinding(binding) }));
        """,
    )
    observed = json.loads(result)
    assert observed["binding"] == expected
    if edit["nextTool"] == "antigravity-cli":
        assert observed["summary"] == "antigravity-cli · gemini-2.5-pro · effort=medium"


def test_role_matrix_model_schema_and_custom_datalist_entry():
    run_console(_TOOLS, """
    const { bindingFields } = await import('./binding-fields.js');
    const codex = component('codex', ['model']);
    const tools = { implementer: [codex, component('deepseek-cli', ['executable'])] };
    assert.equal(rm.supportsModelField(tools, 'implementer', 'codex', catalog), true);
    assert.equal(rm.supportsModelField(tools, 'implementer', 'deepseek-cli', catalog), false);

    codex.configuration.properties.model.title = 'Model ID';
    const custom = { tool: 'codex', model: 'custom-model-v9' };
    const fields = bindingFields(codex, custom, { modelCatalog: catalog });
    const lists = fields.element.querySelectorAll('datalist');
    assert.equal(lists.length, 1);
    assert.ok(lists[0].getAttribute('id'));
    assert.equal(fields.element.querySelector('input').getAttribute('list'), lists[0].getAttribute('id'));
    assert.deepEqual(lists[0].querySelectorAll('option').map(o => o.value), ['gpt-5.4', 'gpt-5.4-mini']);
    assert.deepEqual(fields.read(), { tool: 'codex', model: 'custom-model-v9' });
    assert.equal(bindingFields(codex, { tool: 'codex' }, {}).element.querySelector('datalist'), null);
    """)


_MATRIX = """
const { app } = await import('./state.js');
const project = { id: 'demo', repo: 'demo', revision: 4 };
const data = { project, configuration: { project: { revision: 4 }, layers: {} } };
const defaults = ['codex', 'claude-code', 'antigravity-cli'];
const tools = {
  inspector: [...defaults.map(tool => component(tool)), component('command', [], ['tool', 'argv'])],
  implementer: [
    component('codex', ['model', 'sandbox', 'reasoning_effort']),
    component('claude-code', ['model', 'effort']),
    component('antigravity-cli', ['model', 'effort']),
    component('deepseek-cli', ['executable']),
    component('mini-swe-agent', ['model'], ['tool', 'model']),
  ],
  'experiment-planner': defaults.map(tool => component(tool)),
};
app.project = 'demo';
app.data = data;
app.bootstrap = { state_directory: 'home', tools };

const templates = ['repository-governance', 'large-change'];
function role(name, title, icon, options = {}, scopes = templates) {
  return {
    role: name, title, icon, description: 'desc', templates: scopes,
    binding: { tool: 'codex', ...options }, source: { kind: 'project' }, validation: { valid: true },
    compatible_tools: tools[name].map(item => item.tool),
  };
}
for (const entry of Object.values(catalog)) entry.suggested_models = entry.suggested_models.slice(0, 1);
const snapshot = {
  schema_version: 1, project, template: null, templates: [...templates, 'training-optimization'],
  roles: [
    role('inspector', '仓库盘点 Agent <img src=x onerror=alert(1)>', '⌕', { sandbox: 'read-only' }),
    role('implementer', '实现 Agent', '⌘', { sandbox: 'workspace-write', reasoning_effort: 'medium' }),
    role('experiment-planner', '实验规划 Agent', '◈', {}, ['training-optimization']),
  ],
  model_catalog: catalog,
};

let mode = 'normal';
let releaseGet;
serve(async ({ url, method, body }) => {
  const matrix = '/api/projects/demo/role-bindings';
  if (method === 'GET' && url === matrix) {
    if (mode === 'delay_get') await new Promise(resolve => { releaseGet = resolve; });
    if (mode === '404') return failure(404, 'Not Found');
    return ok(snapshot);
  }
  if (method === 'POST' && url === matrix + '/preview') {
    if (mode === 'stale_preview') return failure(400, 'Project revision mismatch: expected 5 <script>x</script>');
    const unchanged = mode === 'zero_changes';
    const changes = Object.entries(body.bindings).map(([role, after]) => {
      const before = unchanged ? after : snapshot.roles.find(item => item.role === role).binding;
      return { role, before, after, changed: JSON.stringify(before) !== JSON.stringify(after) };
    });
    return ok({
      schema_version: 1, project: { id: 'demo', revision: 4 }, expected_revision: 4,
      profile: null, template: body.template || null, changes, resolved_bindings: body.bindings,
      changed_count: changes.filter(c => c.changed).length, preview_sha256: (unchanged ? 'a' : 'b').repeat(64),
    });
  }
  if (method === 'PUT' && url === matrix) {
    if (mode === 'stale_apply') return failure(400, 'Stale revision on apply: expected 5');
    return ok({ project: { id: 'demo', revision: 5 }, configuration: {}, updated_roles: Object.keys(body.bindings) });
  }
});

const refreshes = [];
function mount() {
  const panel = rm.roleMatrixPanel(data, '/api/projects/demo', { refresh: async id => { refreshes.push(id); } });
  body.append(panel);
  return panel;
}
const panel = mount();
await settle();
const get = selector => panel.querySelector(selector);
const control = name => get('[data-role-matrix-' + name + ']');
const click = name => control(name).dispatch('click');
const sent = method => requests.filter(r => r.method === method);
"""


_MATRIX_EDITS = """
async function switchImplementer() {
  await edit(get('[data-role-tool="implementer"]'), 'deepseek-cli');
}

async function applyAtStaleRevision() {
  await switchImplementer();
  await click('preview');
  mode = 'stale_apply';
  await click('apply');
  // Retain the observation window for unintended retries after a failed PUT.
  await new Promise(resolve => setTimeout(resolve, 15));
  mode = 'normal';
}

async function previewBatchAfterReset() {
  await applyAtStaleRevision();
  await click('reset');
  await edit(get('[data-role-tool="inspector"]'), 'antigravity-cli');
  await edit(get('[data-role-tool="experiment-planner"]'), 'antigravity-cli');
  await edit(get('[data-role-effort="implementer"]'), 'high');
  const batch = get('[data-batch-tool="antigravity-cli"]');
  batch.querySelector('input').value = 'gemini-2.5-pro';
  batch.querySelector('select').value = 'high';
  await batch.querySelector('button').dispatch('click');
  await click('preview');
}

async function editPreviewedModel() {
  await previewBatchAfterReset();
  const input = get('[data-role-model="inspector"]');
  await edit(input, 'gemini-2.5-pro-custom', 'input');
  return input;
}

async function applyTrainingTemplate() {
  await editPreviewedModel();
  await get('[data-template-filter="training-optimization"]').dispatch('click');
  await click('preview');
  await click('apply');
}

async function previewUnchanged() {
  await applyTrainingTemplate();
  mode = 'zero_changes';
  await click('preview');
}

async function previewStale() {
  await previewUnchanged();
  mode = 'stale_preview';
  await click('preview');
}

async function mountUnavailable() {
  await previewStale();
  mode = '404';
  const unavailable = mount();
  await settle();
  return unavailable;
}
"""


def _run_matrix(script: str):
    run_console(_TOOLS, _MATRIX, _MATRIX_EDITS, script)


def test_role_matrix_renders_literal_titles_and_disables_tools_with_extra_requirements():
    _run_matrix("""
    assert.equal(panel.querySelectorAll('img').length, 0);
    assert.ok(panel.textContent.includes('<img src=x onerror=alert(1)>'));
    const options = get('[data-role-tool="inspector"]').querySelectorAll('option');
    assert.equal(options.find(o => o.value === 'command').disabled, true);
    """)


def test_role_matrix_previews_only_changed_role_without_unsupported_model():
    _run_matrix("""
    await switchImplementer();
    assert.equal(get('[data-role-model="implementer"]'), null);
    assert.ok(get('[data-role-model-unsupported="implementer"]'));
    assert.equal(get('[data-batch-tool="deepseek-cli"]'), null);
    await click('preview');
    assert.deepEqual(sent('POST')[0].body.bindings, { implementer: { tool: 'deepseek-cli' } });
    assert.equal(sent('PUT').length, 0);
    """)


def test_role_matrix_stale_apply_disables_confirmation_without_retry():
    _run_matrix("""
    await applyAtStaleRevision();
    assert.equal(sent('PUT').length, 1);
    assert.ok(control('error-slot').textContent.includes('Stale revision on apply: expected 5'));
    assert.equal(control('apply').disabled, true);
    assert.deepEqual(refreshes, []);
    """)


def test_role_matrix_reset_and_batch_override_only_matching_tools_before_confirm():
    _run_matrix("""
    await previewBatchAfterReset();
    const preview = sent('POST').at(-1);
    assert.ok(preview.url.endsWith('/preview'));
    assert.equal(preview.body.revision, 4);
    const batch = { tool: 'antigravity-cli', model: 'gemini-2.5-pro', effort: 'high' };
    assert.deepEqual(preview.body.bindings, {
      inspector: batch, 'experiment-planner': batch,
      implementer: { tool: 'codex', sandbox: 'workspace-write', reasoning_effort: 'high' },
    });
    assert.equal(control('apply').disabled, false);
    assert.equal(sent('PUT').length, 1); // Only the rejected apply before reset.
    """)


def test_role_matrix_inline_edit_invalidates_preview_and_preserves_input():
    _run_matrix("""
    const input = await editPreviewedModel();
    assert.ok(get('[data-role-model="inspector"]') === input);
    assert.equal(control('apply').disabled, true);
    assert.equal(control('preview-slot').children.length, 0);
    """)


def test_role_matrix_confirmation_binds_filtered_preview_revision_and_digest():
    _run_matrix("""
    await applyTrainingTemplate();
    const preview = sent('POST').at(-1).body;
    assert.deepEqual(Object.keys(preview.bindings), ['experiment-planner']);
    assert.equal(preview.template, 'training-optimization');
    const request = sent('PUT').at(-1);
    assert.deepEqual(request.body, {
      revision: 4,
      bindings: { 'experiment-planner': { tool: 'antigravity-cli', model: 'gemini-2.5-pro', effort: 'high' } },
      preview_sha256: 'b'.repeat(64),
    });
    assert.equal(request.headers['X-Ergora-Request'], '1');
    assert.deepEqual(refreshes, ['demo']);
    """)


def test_role_matrix_zero_change_preview_cannot_be_confirmed():
    _run_matrix("""
    await previewUnchanged();
    assert.equal(sent('POST').length, 4);
    assert.equal(control('apply').disabled, true);
    """)


def test_role_matrix_stale_preview_stays_disabled_and_escapes_errors():
    _run_matrix("""
    await previewStale();
    assert.ok(control('error-slot').textContent.includes('Project revision mismatch: expected 5 <script>x</script>'));
    assert.equal(panel.querySelectorAll('script').length, 0);
    assert.equal(control('apply').disabled, true);
    """)


def test_role_matrix_unavailable_endpoint_displays_fallback():
    _run_matrix("""
    const unavailable = await mountUnavailable();
    assert.ok(unavailable.textContent.includes('尚未挂载'));
    assert.ok(unavailable.textContent.includes('role-bindings'));
    """)


def test_role_matrix_discards_previous_project_read_after_endpoint_recovery():
    _run_matrix("""
    await mountUnavailable();
    mode = 'delay_get';
    const scoped = mount();
    app.project = 'other-project';
    releaseGet();
    await settle();
    assert.equal(scoped.querySelectorAll('table').length, 0);
    assert.deepEqual(refreshes, ['demo']);
    """)


def test_studio_palette_and_tools_view_wire_role_matrix():
    studio_text = (CONSOLE_DIR / "studio.js").read_text(encoding="utf-8")
    tools_text = (CONSOLE_DIR / "tools.js").read_text(encoding="utf-8")
    assert "role-matrix-panel" in studio_text
    assert "切换角色后端与模型矩阵" in studio_text
    assert 'import { roleMatrixPanel, summarizeBinding } from "./role-matrix.js";' in tools_text
    assert "roleMatrixPanel(data, base, { refresh })" in tools_text
    assert "modelCatalog: app.bootstrap?.model_catalog || null" in tools_text


def test_research_binding_fields_round_trip_catalog_booleans():
    result = run_console("const components = " + json.dumps(tools.catalog()["research"]) + ";", """
const { bindingFields } = await import('./binding-fields.js');
const saved = [];
for (const component of components) {
  const initial = {allow_private: true, trust_proxy_egress: false, endpoint: 'https://search.example/query'};
  const fields = bindingFields(component, initial);
  for (const name of ['allow_private', 'trust_proxy_egress']) {
    const control = fields.element.querySelector('[name="' + name + '"]');
    assert.equal(control.tagName, 'INPUT');
    assert.equal(control.getAttribute('type'), 'checkbox');
    assert.equal(control.required, false);
    assert.equal(control.checked, initial[name]);
    assert.equal(fields.read()[name], initial[name]);
    control.checked = !control.checked;
    assert.equal(fields.read()[name], !initial[name]);
  }
  saved.push(fields.read());
}
console.log(JSON.stringify(saved));
""")
    saved = json.loads(result)
    assert {item["tool"] for item in saved} == {"urls", "search-endpoint"}
    for item in saved:
        bindings.validate_binding("research", item)


def test_research_view_uses_catalog_operations_and_preserves_history():
    run_console("const components = " + json.dumps(tools.catalog()["research"]) + ";", """
const { app } = await import('./state.js');
const { researchView } = await import('./research.js');
app.bootstrap = {tools: {research: components}};
function render(tool) {
  const data = {project: {id: 'demo'}, configuration: {layers: {research: {binding: {tool}}}},
    research: {proposals: [], runs: [{id: 'prior-run', status: 'succeeded', bytes: 5}]}};
  body.replaceChildren(...researchView(data, '/demo', {}));
  assert.ok(body.textContent.includes('prior-run'));
  return body.querySelector('[name="urls"]');
}
assert.equal(render('urls').tagName, 'TEXTAREA');
assert.equal(render('search-endpoint'), null);
assert.equal(body.querySelector('form'), null);
assert.ok(body.textContent.includes('ergora project research query demo'));
components.find(c => c.tool === 'urls').operations = [];
assert.equal(render('urls'), null);
""")


def test_agent_and_frozen_leaf_effort_follow_selection_independently_of_saved_sessions():
    from ergora.configuration.routing import model_catalog
    from ergora.runtime.budget_clock import MAX_AGENT_WALL_SECONDS

    run_console("const catalog = " + json.dumps(model_catalog()) + ";", f"const wall = {MAX_AGENT_WALL_SECONDS};", """
const { app } = await import('./state.js');
const { agentDialog, compositionDialog } = await import('./agents.js');
const { node } = await import('./ui.js');
const dialog = node('dialog', {id: 'dialog'}, node('div', {id: 'dialog-content'}));
dialog.showModal = () => { dialog.open = true; };
dialog.close = () => { dialog.open = false; };
body.append(dialog);
FakeNode.prototype.closest = function(sel) {
  return this.matches(sel) ? this : this.parentElement?.closest(sel);
};
globalThis.FormData = class extends Map {
  constructor(form) {
    super(form.querySelectorAll('[name]').filter(c => c.getAttribute('type') !== 'checkbox' || c.checked)
      .map(c => [c.getAttribute('name'), c.value]));
  }
};
app.agentRoles = ['implementer', 'reviewer'];
const roles = {implementer: 'codex', reviewer: 'claude-code'};
const pairs = fn => Object.fromEntries(Object.entries(roles).map(([role, tool]) => [role, fn(tool)]));
app.layers = pairs(tool => [tool]);
app.bootstrap = {templates: [], model_catalog: catalog, max_agent_wall_seconds: wall,
  tools: pairs(tool => [{tool, supported: true, invocation_modes: ['text-only']}])};
app.project = 'demo';
app.data = {project: {id: app.project, revision: 1}, configuration: {layers: pairs(tool => ({binding: {tool}}))}};
serve(req => req.method === 'GET' ? ok({sessions: [], next_after: null}) : ok({status: 'succeeded'}));
const field = name => dialog.querySelector('[name="' + name + '"]');
const submit = async name => field(name).closest('form').dispatch('submit');
agentDialog(app.data, '/demo', () => {});
assert.equal(field('timeout').getAttribute('max'), String(wall));
assert(field('effort').children.some(c => c.value === 'persistent'));
field('save_session').checked = false;
await edit(field('effort'), 'persistent');
await submit('role');
assert.equal(requests.at(-1).body.effort, 'persistent');
assert.equal(requests.at(-1).body.session_intent, undefined);
await edit(field('role'), 'reviewer');
assert(!field('effort').children.some(c => c.value === 'persistent'));
field('save_session').checked = true;
await submit('role');
assert.equal(requests.at(-1).body.effort, null);
assert(requests.at(-1).body.session_intent);
compositionDialog(app.data, '/demo', dialog);
await edit(field('backend'), 'codex');
await edit(field('effort'), 'persistent');
await submit('directory');
assert.equal(requests.at(-1).body.effort, 'persistent');
await edit(field('timeout'), String(wall));
await submit('timeout');
assert.equal(requests.at(-1).body.timeout, wall);
assert.equal(requests.at(-1).body.effort, 'persistent');
""")
