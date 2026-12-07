from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_DIR = REPO_ROOT / "src" / "ergora" / "data" / "console"
NODE_BIN = shutil.which("node")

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


def _run_node_module_test(script: str) -> dict:
    assert NODE_BIN is not None, "node binary required for console ES module tests"
    proc = subprocess.run(
        [NODE_BIN, "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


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


@pytest.mark.skipif(NODE_BIN is None, reason="node binary not available")
def test_role_matrix_pure_helpers_and_binding_fields_datalist():
    console_uri = CONSOLE_DIR.resolve().as_uri()
    script = f"""
const listeners = new Map();
class FakeNode {{
  constructor(tag, text = null) {{
    this.tagName = tag ? tag.toUpperCase() : '#text';
    this.nodeType = tag ? 1 : 3;
    this.textContent = text === null ? '' : String(text);
    this.children = [];
    this.parentElement = null;
    this.attributes = {{}};
    this.listeners = new Map();
    this.value = '';
    this.disabled = false;
    this.hidden = false;
    this.required = false;
    this.selected = false;
    this.className = '';
  }}
  get isConnected() {{ return true; }}
  setAttribute(k, v) {{
    this.attributes[k] = String(v);
    if (k === 'class') this.className = String(v);
  }}
  getAttribute(k) {{ return this.attributes[k] ?? null; }}
  append(...items) {{
    for (const item of items) {{
      if (item === null || item === undefined) continue;
      const child = item instanceof FakeNode ? item : new FakeNode(null, item);
      child.parentElement = this;
      this.children.push(child);
    }}
  }}
  replaceChildren(...items) {{
    this.children = [];
    this.append(...items);
  }}
  addEventListener(type, fn) {{
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
  querySelectorAll(sel) {{
    const out = [];
    const tags = sel.split(',').map((s) => s.trim().toUpperCase());
    const walk = (n) => {{
      for (const c of n.children) {{
        if (c.nodeType === 1) {{
          if (tags.includes(c.tagName)) out.push(c);
          walk(c);
        }}
      }}
    }};
    walk(this);
    return out;
  }}
}}
globalThis.Node = FakeNode;
globalThis.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
globalThis.document = {{
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => new FakeNode(null, text),
  querySelector: () => null,
}};

const rm = await import("{console_uri}/role-matrix.js");
const bf = await import("{console_uri}/binding-fields.js");

const catalog = {{
  codex: {{
    provider_family: "openai",
    effort_field: "reasoning_effort",
    effort_choices: ["low", "medium", "high", "xhigh"],
    suggested_models: ["gpt-5.4", "gpt-5.4-mini"],
  }},
  "claude-code": {{
    provider_family: "anthropic",
    effort_field: "effort",
    effort_choices: ["low", "medium", "high", "max"],
    suggested_models: ["claude-sonnet-4-5", "claude-opus-4-1"],
  }},
  "antigravity-cli": {{
    provider_family: "google",
    effort_field: "effort",
    effort_choices: ["low", "medium", "high"],
    suggested_models: ["gemini-2.5-pro", "gemini-2.5-flash"],
  }},
}};

// 1. Same-tool edit preserves sandbox while updating model and reasoning_effort
const sameTool = rm.normalizeRoleBinding({{
  originalBinding: {{ tool: "codex", sandbox: "workspace-write", reasoning_effort: "low" }},
  nextTool: "codex",
  model: "gpt-5.4",
  effort: "high",
  modelCatalog: catalog,
}});

// 2. Cross-tool switch drops sandbox and reasoning_effort cleanly (no parameter leak!)
const crossTool = rm.normalizeRoleBinding({{
  originalBinding: {{ tool: "codex", sandbox: "workspace-write", reasoning_effort: "high", model: "gpt-5.4" }},
  nextTool: "antigravity-cli",
  model: "gemini-2.5-pro",
  effort: "medium",
  modelCatalog: catalog,
}});

// 3. Clearing optional model/effort omits empty keys
const cleared = rm.normalizeRoleBinding({{
  originalBinding: {{ tool: "claude-code", model: "claude-opus-4-1", effort: "max" }},
  nextTool: "claude-code",
  model: "   ",
  effort: "",
  modelCatalog: catalog,
}});

// 3b. allowModel=false omits model even if provided (e.g., deepseek-cli schema without model property)
const noModelTool = rm.normalizeRoleBinding({{
  originalBinding: {{ tool: "deepseek-cli", executable: "/usr/local/bin/dsh" }},
  nextTool: "deepseek-cli",
  model: "should-be-omitted",
  effort: "",
  modelCatalog: catalog,
  allowModel: false,
}});
const bootstrapToolsSample = {{
  implementer: [
    {{ tool: "codex", configuration: {{ required: ["tool"], properties: {{ tool: {{ const: "codex" }}, model: {{ type: "string" }} }} }} }},
    {{ tool: "deepseek-cli", configuration: {{ required: ["tool"], properties: {{ tool: {{ const: "deepseek-cli" }}, executable: {{ type: "string" }} }} }} }},
  ],
}};
const codexSupportsModel = rm.supportsModelField(bootstrapToolsSample, "implementer", "codex", catalog);
const deepseekSupportsModel = rm.supportsModelField(bootstrapToolsSample, "implementer", "deepseek-cli", catalog);

// 4. bindingFields datalist enhancement + custom model ID + null catalog fallback
const codexComponent = {{
  tool: "codex",
  configuration: {{
    required: ["tool"],
    properties: {{
      tool: {{ const: "codex" }},
      model: {{ type: "string", title: "Model ID" }},
    }},
  }},
}};
const withCat = bf.bindingFields(codexComponent, {{ tool: "codex", model: "custom-model-v9" }}, {{ modelCatalog: catalog }});
const inputs = withCat.element.querySelectorAll("input");
const datalists = withCat.element.querySelectorAll("datalist");
const options = datalists[0] ? datalists[0].querySelectorAll("option").map((o) => o.value) : [];
const readWithCat = withCat.read();

const withoutCat = bf.bindingFields(codexComponent, {{ tool: "codex" }}, {{}});
const datalistsWithout = withoutCat.element.querySelectorAll("datalist");

console.log(JSON.stringify({{
  sameTool,
  crossTool,
  cleared,
  noModelTool,
  codexSupportsModel,
  deepseekSupportsModel,
  summaryCross: rm.summarizeBinding(crossTool),
  hasDatalist: datalists.length === 1,
  inputListAttr: inputs[0].getAttribute("list"),
  datalistId: datalists[0].getAttribute("id"),
  options,
  readWithCat,
  datalistsWithout: datalistsWithout.length,
}}));
"""
    res = _run_node_module_test(script)
    assert res["sameTool"] == {
        "tool": "codex",
        "sandbox": "workspace-write",
        "model": "gpt-5.4",
        "reasoning_effort": "high",
    }
    assert res["crossTool"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "medium",
    }
    assert "sandbox" not in res["crossTool"]
    assert "reasoning_effort" not in res["crossTool"]
    assert res["cleared"] == {"tool": "claude-code"}
    assert res["noModelTool"] == {"tool": "deepseek-cli", "executable": "/usr/local/bin/dsh"}
    assert res["codexSupportsModel"] is True
    assert res["deepseekSupportsModel"] is False
    assert res["summaryCross"] == "antigravity-cli · gemini-2.5-pro · effort=medium"
    assert res["hasDatalist"] is True
    assert res["inputListAttr"] == res["datalistId"]
    assert res["options"] == ["gpt-5.4", "gpt-5.4-mini"]
    assert res["readWithCat"] == {"tool": "codex", "model": "custom-model-v9"}
    assert res["datalistsWithout"] == 0


@pytest.mark.skipif(NODE_BIN is None, reason="node binary not available")
def test_role_matrix_end_to_end_preview_confirm_invalidation_errors_and_xss():
    console_uri = CONSOLE_DIR.resolve().as_uri()
    script = f"""
class ClassList {{
  constructor(el) {{ this.el = el; }}
  _parts() {{ return String(this.el.className || '').split(/\\s+/).filter(Boolean); }}
  add(c) {{ const p = new Set(this._parts()); p.add(c); this.el.className = [...p].join(' '); }}
  remove(c) {{ this.el.className = this._parts().filter((x) => x !== c).join(' '); }}
  contains(c) {{ return this._parts().includes(c); }}
  toggle(c, force) {{
    const has = this.contains(c);
    const next = force === undefined ? !has : Boolean(force);
    if (next) this.add(c); else this.remove(c);
    return next;
  }}
}}

class FakeNode {{
  constructor(tag, text = null) {{
    this.tagName = tag ? tag.toUpperCase() : '#text';
    this.nodeType = tag ? 1 : 3;
    this._text = text === null ? '' : String(text);
    this.children = [];
    this.parentElement = null;
    this.attributes = {{}};
    this.listeners = new Map();
    this.value = '';
    this.disabled = false;
    this.hidden = false;
    this.required = false;
    this.selected = false;
    this.className = '';
    this.classList = new ClassList(this);
    this._connected = false;
  }}
  get isConnected() {{
    let cur = this;
    while (cur) {{
      if (cur._connected) return true;
      cur = cur.parentElement;
    }}
    return false;
  }}
  get textContent() {{
    if (this.nodeType === 3) return this._text;
    return this.children.map((c) => c.textContent).join('');
  }}
  set textContent(v) {{
    if (this.nodeType === 3) {{ this._text = String(v); return; }}
    this.children = [new FakeNode(null, String(v))];
  }}
  setAttribute(k, v) {{
    this.attributes[k] = String(v);
    if (k === 'class') this.className = String(v);
  }}
  getAttribute(k) {{
    if (k === 'class') return this.className;
    return this.attributes[k] ?? null;
  }}
  append(...items) {{
    for (const item of items) {{
      if (item === null || item === undefined) continue;
      const child = item instanceof FakeNode ? item : new FakeNode(null, item);
      child.parentElement = this;
      this.children.push(child);
    }}
  }}
  replaceChildren(...items) {{
    for (const c of this.children) c.parentElement = null;
    this.children = [];
    this.append(...items);
  }}
  addEventListener(type, fn) {{
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }}
  async dispatch(type, event = {{}}) {{
    const fns = this.listeners.get(type) || [];
    for (const fn of fns) {{
      await fn({{ target: this, currentTarget: this, preventDefault: () => {{}}, ...event }});
    }}
  }}
  _matches(sel) {{
    if (this.nodeType !== 1) return false;
    const attrEq = sel.match(/^\\[([^=\\]]+)="([^"]*)"\\]$/);
    if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
    const attrOnly = sel.match(/^\\[([^=\\]]+)\\]$/);
    if (attrOnly) return this.getAttribute(attrOnly[1]) !== null;
    if (sel.startsWith('#')) return this.getAttribute('id') === sel.slice(1);
    if (sel.startsWith('.')) {{
      return sel.slice(1).split('.').every((cls) => this.classList.contains(cls));
    }}
    return this.tagName === sel.toUpperCase();
  }}
  querySelectorAll(sel) {{
    const out = [];
    const walk = (n) => {{
      for (const c of n.children) {{
        if (c._matches(sel)) out.push(c);
        if (c.nodeType === 1) walk(c);
      }}
    }};
    walk(this);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
}}

const body = new FakeNode('body');
body._connected = true;
const noticeEl = new FakeNode('div');
noticeEl.setAttribute('id', 'notice');
body.append(noticeEl);

globalThis.Node = FakeNode;
globalThis.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
globalThis.document = {{
  body,
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (text) => new FakeNode(null, text),
  querySelector: (sel) => body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
}};

const requests = [];
let mockMode = 'normal';
const SAMPLE_ROLE_BINDINGS = {{
  schema_version: 1,
  project: {{ id: 'demo', repo: '/tmp/demo', revision: 4 }},
  template: null,
  templates: ['repository-governance', 'large-change', 'training-optimization'],
  roles: [
    {{
      role: 'inspector',
      title: '仓库盘点 Agent <img src=x onerror=alert(1)>',
      description: 'desc',
      icon: '⌕',
      binding: {{ tool: 'codex', sandbox: 'read-only' }},
      source: {{ kind: 'project' }},
      validation: {{ valid: true }},
      templates: ['repository-governance', 'large-change'],
      compatible_tools: ['codex', 'claude-code', 'antigravity-cli', 'command'],
    }},
    {{
      role: 'implementer',
      title: '实现 Agent',
      description: 'desc',
      icon: '⌘',
      binding: {{ tool: 'codex', sandbox: 'workspace-write', reasoning_effort: 'medium' }},
      source: {{ kind: 'project' }},
      validation: {{ valid: true }},
      templates: ['repository-governance', 'large-change'],
      compatible_tools: ['codex', 'claude-code', 'antigravity-cli', 'deepseek-cli', 'mini-swe-agent'],
    }},
    {{
      role: 'experiment-planner',
      title: '实验规划 Agent',
      description: 'desc',
      icon: '◈',
      binding: {{ tool: 'codex' }},
      source: {{ kind: 'project' }},
      validation: {{ valid: true }},
      templates: ['training-optimization'],
      compatible_tools: ['codex', 'claude-code', 'antigravity-cli'],
    }},
  ],
  model_catalog: {{
    codex: {{
      provider_family: 'openai',
      effort_field: 'reasoning_effort',
      effort_choices: ['low', 'medium', 'high', 'xhigh'],
      suggested_models: ['gpt-5.4'],
    }},
    'claude-code': {{
      provider_family: 'anthropic',
      effort_field: 'effort',
      effort_choices: ['low', 'medium', 'high', 'max'],
      suggested_models: ['claude-sonnet-4-5'],
    }},
    'antigravity-cli': {{
      provider_family: 'google',
      effort_field: 'effort',
      effort_choices: ['low', 'medium', 'high'],
      suggested_models: ['gemini-2.5-pro'],
    }},
  }},
}};

let pendingGetResolve = null;
globalThis.fetch = async (url, options = {{}}) => {{
  const method = options.method || 'GET';
  const bodyObj = options.body ? JSON.parse(options.body) : null;
  requests.push({{ url, method, headers: options.headers || {{}}, body: bodyObj }});
  if (mockMode === 'delay_get' && method === 'GET') {{
    await new Promise((r) => {{ pendingGetResolve = r; }});
  }}
  if (mockMode === '404' && url.endsWith('/role-bindings') && method === 'GET') {{
    return {{ ok: false, status: 404, text: async () => JSON.stringify({{ error: 'Not Found' }}) }};
  }}
  if (url.endsWith('/role-bindings') && method === 'GET') {{
    return {{ ok: true, status: 200, json: async () => structuredClone(SAMPLE_ROLE_BINDINGS) }};
  }}
  if (url.endsWith('/role-bindings/preview') && method === 'POST') {{
    if (mockMode === 'stale_preview') {{
      return {{ ok: false, status: 400, text: async () => JSON.stringify({{ error: 'Project revision mismatch: expected 5 <script>x</script>' }}) }};
    }}
    if (mockMode === 'zero_changes') {{
      return {{
        ok: true,
        status: 200,
        json: async () => ({{
          schema_version: 1,
          project: {{ id: 'demo', revision: 4 }},
          expected_revision: 4,
          profile: null,
          template: bodyObj.template || null,
          changes: Object.entries(bodyObj.bindings).map(([role, after]) => ({{ role, before: after, after, changed: false }})),
          resolved_bindings: bodyObj.bindings,
          changed_count: 0,
          preview_sha256: 'a'.repeat(64),
        }}),
      }};
    }}
    const changes = Object.entries(bodyObj.bindings).map(([role, after]) => {{
      const cur = SAMPLE_ROLE_BINDINGS.roles.find((r) => r.role === role).binding;
      return {{ role, before: cur, after, changed: JSON.stringify(cur) !== JSON.stringify(after) }};
    }});
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        schema_version: 1,
        project: {{ id: 'demo', revision: 4 }},
        expected_revision: 4,
        profile: null,
        template: bodyObj.template || null,
        changes,
        resolved_bindings: bodyObj.bindings,
        changed_count: changes.filter((c) => c.changed).length,
        preview_sha256: 'b'.repeat(64),
      }}),
    }};
  }}
  if (url.endsWith('/role-bindings') && method === 'PUT') {{
    if (mockMode === 'stale_apply') {{
      return {{ ok: false, status: 400, text: async () => JSON.stringify({{ error: 'Stale revision on apply: expected 5' }}) }};
    }}
    return {{
      ok: true,
      status: 200,
      json: async () => ({{
        project: {{ id: 'demo', revision: 5 }},
        configuration: {{}},
        updated_roles: Object.keys(bodyObj.bindings),
      }}),
    }};
  }}
  throw new Error('Unexpected fetch: ' + method + ' ' + url);
}};

const {{ app }} = await import("{console_uri}/state.js");
const {{ roleMatrixPanel }} = await import("{console_uri}/role-matrix.js");

const data = {{
  project: {{ id: 'demo', repo: '/tmp/demo', revision: 4 }},
  configuration: {{ project: {{ revision: 4 }}, layers: {{}} }},
}};
app.project = 'demo';
app.data = data;
app.bootstrap = {{
  state_directory: '/tmp/ergora-home',
  tools: {{
    inspector: [
      {{ tool: 'codex', configuration: {{ required: ['tool'] }} }},
      {{ tool: 'claude-code', configuration: {{ required: ['tool'] }} }},
      {{ tool: 'antigravity-cli', configuration: {{ required: ['tool'] }} }},
      {{ tool: 'command', configuration: {{ required: ['tool', 'argv'] }} }},
    ],
    implementer: [
      {{ tool: 'codex', configuration: {{ required: ['tool'], properties: {{ tool: {{ const: 'codex' }}, model: {{ type: 'string' }}, sandbox: {{ type: 'string' }}, reasoning_effort: {{ type: 'string' }} }} }} }},
      {{ tool: 'claude-code', configuration: {{ required: ['tool'], properties: {{ tool: {{ const: 'claude-code' }}, model: {{ type: 'string' }}, effort: {{ type: 'string' }} }} }} }},
      {{ tool: 'antigravity-cli', configuration: {{ required: ['tool'], properties: {{ tool: {{ const: 'antigravity-cli' }}, model: {{ type: 'string' }}, effort: {{ type: 'string' }} }} }} }},
      {{ tool: 'deepseek-cli', configuration: {{ required: ['tool'], properties: {{ tool: {{ const: 'deepseek-cli' }}, executable: {{ type: 'string' }} }} }} }},
      {{ tool: 'mini-swe-agent', configuration: {{ required: ['tool', 'model'], properties: {{ tool: {{ const: 'mini-swe-agent' }}, model: {{ type: 'string' }} }} }} }},
    ],
    'experiment-planner': [
      {{ tool: 'codex', configuration: {{ required: ['tool'] }} }},
      {{ tool: 'claude-code', configuration: {{ required: ['tool'] }} }},
      {{ tool: 'antigravity-cli', configuration: {{ required: ['tool'] }} }},
    ],
  }},
}};

const refreshes = [];
const panelEl = roleMatrixPanel(data, '/api/projects/demo', {{
  refresh: async (id) => {{ refreshes.push(id); }},
}});
body.append(panelEl);
await new Promise((r) => setTimeout(r, 15));

// Verify XSS text safety: zero <img> tags injected even though profile title has <img ...>
const xssImgCount = panelEl.querySelectorAll('img').length;
const hasLiteralImgText = panelEl.textContent.includes('<img src=x onerror=alert(1)>');

// Verify command tool option is disabled in inspector select (extra required field argv)
const inspectorSelect = panelEl.querySelector('[data-role-tool="inspector"]');
const commandOptDisabled = inspectorSelect.querySelectorAll('option').find((o) => o.value === 'command')?.disabled === true;

// Verify single-role delta (TB-B2): editing ONLY 1 of 3 visible roles sends ONLY that 1 role to /preview!
const singleRoleToolSelect = panelEl.querySelector('[data-role-tool="implementer"]');
singleRoleToolSelect.value = 'deepseek-cli';
await singleRoleToolSelect.dispatch('change');
// TB-B3: deepseek-cli has no model property in schema -> no model input or batch row for deepseek-cli!
const deepseekHasModelInput = panelEl.querySelector('[data-role-model="implementer"]') !== null;
const deepseekShowsUnsupportedHint = panelEl.querySelector('[data-role-model-unsupported="implementer"]') !== null;
const deepseekHasBatchRow = panelEl.querySelector('[data-batch-tool="deepseek-cli"]') !== null;

await panelEl.querySelector('[data-role-matrix-preview]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const singleRoleDeltaPreviewReq = requests.filter((r) => r.method === 'POST').at(-1);

// Verify stale revision 400 on PUT apply -> surfaces error, clears preview, ZERO automatic retries!
mockMode = 'stale_apply';
const putsBeforeStaleApply = requests.filter((r) => r.method === 'PUT').length;
await panelEl.querySelector('[data-role-matrix-apply]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const putsAfterStaleApply = requests.filter((r) => r.method === 'PUT').length;
const staleApplyErrorText = panelEl.querySelector('[data-role-matrix-error-slot]').textContent;
const applyDisabledAfterStaleApply = panelEl.querySelector('[data-role-matrix-apply]').disabled === true;
mockMode = 'normal';

// Reset draft cleanly before testing manual per-role + tool batch flow
await panelEl.querySelector('[data-role-matrix-reset]').dispatch('click');

// Manually switch inspector & experiment-planner to antigravity-cli and raise implementer effort to high
const inspSel = panelEl.querySelector('[data-role-tool="inspector"]');
inspSel.value = 'antigravity-cli';
await inspSel.dispatch('change');
const expSel = panelEl.querySelector('[data-role-tool="experiment-planner"]');
expSel.value = 'antigravity-cli';
await expSel.dispatch('change');
const implEffort = panelEl.querySelector('[data-role-effort="implementer"]');
implEffort.value = 'high';
await implEffort.dispatch('change');

// Tool-level batch override for antigravity-cli -> fills inspector & experiment-planner, leaves implementer (codex) untouched
const agyBatchRow = panelEl.querySelector('[data-batch-tool="antigravity-cli"]');
const agyBatchModel = agyBatchRow.querySelector('input');
const agyBatchEffort = agyBatchRow.querySelector('select');
const agyBatchApply = agyBatchRow.querySelector('button');
agyBatchModel.value = 'gemini-2.5-pro';
agyBatchEffort.value = 'high';
await agyBatchApply.dispatch('click');

// Apply preview (Step 1) -> zero PUT requests yet
const previewBtn = panelEl.querySelector('[data-role-matrix-preview]');
await previewBtn.dispatch('click');
await new Promise((r) => setTimeout(r, 15));

const previewReq = requests.filter((r) => r.method === 'POST' && r.url.endsWith('/preview')).at(-1);
const applyBtnAfterPreview = panelEl.querySelector('[data-role-matrix-apply]');
const applyEnabledAfterPreview = !applyBtnAfterPreview.disabled;
const putCountBeforeConfirm = requests.filter((r) => r.method === 'PUT').length - putsAfterStaleApply;

// Inline edit model input after preview -> MUST invalidate preview WITHOUT replacing input element!
const inspectorModelInput = panelEl.querySelector('[data-role-model="inspector"]');
inspectorModelInput.value = 'gemini-2.5-pro-custom';
await inspectorModelInput.dispatch('input');
const sameInputNodeStillMounted = panelEl.querySelector('[data-role-model="inspector"]') === inspectorModelInput;
const applyDisabledAfterInlineEdit = panelEl.querySelector('[data-role-matrix-apply]').disabled === true;
const previewClearedAfterInlineEdit = panelEl.querySelector('[data-role-matrix-preview-slot]').children.length === 0;

// Filter to training-optimization -> only experiment-planner in payload!
const trainingPill = panelEl.querySelector('[data-template-filter="training-optimization"]');
await trainingPill.dispatch('click');
await panelEl.querySelector('[data-role-matrix-preview]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const trainingPreviewReq = requests.filter((r) => r.method === 'POST').at(-1);

// Confirm apply -> sends PUT with revision + resolved_bindings + preview_sha256 + X-Ergora-Request: 1
await panelEl.querySelector('[data-role-matrix-apply]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const putReq = requests.filter((r) => r.method === 'PUT').at(-1);

// Test zero-change preview keeps Apply disabled
mockMode = 'zero_changes';
await panelEl.querySelector('[data-role-matrix-preview]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const applyDisabledOnZeroChanges = panelEl.querySelector('[data-role-matrix-apply]').disabled === true;

// Test stale revision 400 error surfaces cleanly as text (no <script> injection)
mockMode = 'stale_preview';
await panelEl.querySelector('[data-role-matrix-preview]').dispatch('click');
await new Promise((r) => setTimeout(r, 15));
const staleErrorText = panelEl.querySelector('[data-role-matrix-error-slot]').textContent;
const staleScriptTags = panelEl.querySelectorAll('script').length;

// Test 404 graceful degradation
mockMode = '404';
const degradedEl = roleMatrixPanel(data, '/api/projects/demo', {{ refresh: async () => {{}} }});
body.append(degradedEl);
await new Promise((r) => setTimeout(r, 15));
const degradedNotice = degradedEl.textContent;

// Test scope-change abort when project switches mid-flight
mockMode = 'delay_get';
const scopedEl = roleMatrixPanel(data, '/api/projects/demo', {{ refresh: async () => {{}} }});
body.append(scopedEl);
app.project = 'other-project';
pendingGetResolve();
await new Promise((r) => setTimeout(r, 15));
const scopedAbortedCleanly = scopedEl.querySelectorAll('table').length === 0;

console.log(JSON.stringify({{
  xssImgCount,
  hasLiteralImgText,
  commandOptDisabled,
  deepseekHasModelInput,
  deepseekShowsUnsupportedHint,
  deepseekHasBatchRow,
  singleRoleDeltaRoles: Object.keys(singleRoleDeltaPreviewReq.body.bindings),
  singleRoleDeltaBinding: singleRoleDeltaPreviewReq.body.bindings.implementer,
  staleApplyPutDelta: putsAfterStaleApply - putsBeforeStaleApply,
  staleApplyErrorHasExpected: staleApplyErrorText.includes('Stale revision on apply: expected 5'),
  applyDisabledAfterStaleApply,
  previewReqBody: previewReq.body,
  applyEnabledAfterPreview,
  putCountBeforeConfirm,
  sameInputNodeStillMounted,
  applyDisabledAfterInlineEdit,
  previewClearedAfterInlineEdit,
  trainingPreviewRoles: Object.keys(trainingPreviewReq.body.bindings),
  trainingPreviewTemplate: trainingPreviewReq.body.template,
  putReqBody: putReq.body,
  putReqHeader: putReq.headers['X-Ergora-Request'],
  refreshes,
  applyDisabledOnZeroChanges,
  staleErrorHasMismatch: staleErrorText.includes('Project revision mismatch: expected 5'),
  staleScriptTags,
  degradedHasFallbackText: degradedNotice.includes('尚未挂载') && degradedNotice.includes('role-bindings'),
  scopedAbortedCleanly,
}}));
"""
    res = _run_node_module_test(script)
    assert res["xssImgCount"] == 0
    assert res["hasLiteralImgText"] is True
    assert res["commandOptDisabled"] is True
    assert res["deepseekHasModelInput"] is False
    assert res["deepseekShowsUnsupportedHint"] is True
    assert res["deepseekHasBatchRow"] is False
    assert res["singleRoleDeltaRoles"] == ["implementer"]
    assert res["singleRoleDeltaBinding"] == {"tool": "deepseek-cli"}
    assert res["staleApplyPutDelta"] == 1
    assert res["staleApplyErrorHasExpected"] is True
    assert res["applyDisabledAfterStaleApply"] is True
    assert res["previewReqBody"]["revision"] == 4
    assert res["previewReqBody"]["bindings"]["inspector"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "high",
    }
    assert res["previewReqBody"]["bindings"]["experiment-planner"] == {
        "tool": "antigravity-cli",
        "model": "gemini-2.5-pro",
        "effort": "high",
    }
    assert res["previewReqBody"]["bindings"]["implementer"] == {
        "tool": "codex",
        "sandbox": "workspace-write",
        "reasoning_effort": "high",
    }
    assert "sandbox" not in res["previewReqBody"]["bindings"]["inspector"]
    assert "reasoning_effort" not in res["previewReqBody"]["bindings"]["inspector"]
    assert res["applyEnabledAfterPreview"] is True
    assert res["putCountBeforeConfirm"] == 0
    assert res["sameInputNodeStillMounted"] is True
    assert res["applyDisabledAfterInlineEdit"] is True
    assert res["previewClearedAfterInlineEdit"] is True
    assert res["trainingPreviewRoles"] == ["experiment-planner"]
    assert res["trainingPreviewTemplate"] == "training-optimization"
    assert res["putReqBody"] == {
        "revision": 4,
        "bindings": {
            "experiment-planner": {
                "tool": "antigravity-cli",
                "model": "gemini-2.5-pro",
                "effort": "high",
            }
        },
        "preview_sha256": "b" * 64,
    }
    assert res["putReqHeader"] == "1"
    assert res["refreshes"] == ["demo"]
    assert res["applyDisabledOnZeroChanges"] is True
    assert res["staleErrorHasMismatch"] is True
    assert res["staleScriptTags"] == 0
    assert res["degradedHasFallbackText"] is True
    assert res["scopedAbortedCleanly"] is True


def test_studio_palette_and_tools_view_wire_role_matrix():
    studio_text = (CONSOLE_DIR / "studio.js").read_text(encoding="utf-8")
    tools_text = (CONSOLE_DIR / "tools.js").read_text(encoding="utf-8")
    assert "role-matrix-panel" in studio_text
    assert "切换角色后端与模型矩阵" in studio_text
    assert 'import { roleMatrixPanel, summarizeBinding } from "./role-matrix.js";' in tools_text
    assert "roleMatrixPanel(data, base, { refresh })" in tools_text
    assert "modelCatalog: app.bootstrap?.model_catalog || null" in tools_text
