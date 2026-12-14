"""Run the console's ES modules against a small DOM and recorded HTTP requests."""

import shutil
import subprocess
from pathlib import Path

import pytest

CONSOLE_DIR = Path(__file__).resolve().parents[2] / "src" / "ergora" / "data" / "console"


def run_console(*scripts: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [node, "--input-type=module"],
        input="\n".join((_DOM, _HTTP, *scripts)),
        cwd=CONSOLE_DIR,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


_DOM = r"""
import assert from 'node:assert/strict';
import { setImmediate as settle } from 'node:timers/promises';

class ClassList {
  constructor(el) { this.el = el; }
  parts() { return this.el.className.split(/\s+/).filter(Boolean); }
  contains(c) { return this.parts().includes(c); }
  add(c) { this.el.className = [...new Set([...this.parts(), c])].join(' '); }
  remove(c) { this.el.className = this.parts().filter(x => x !== c).join(' '); }
  toggle(c, force = !this.contains(c)) {
    if (force) this.add(c); else this.remove(c);
    return Boolean(force);
  }
}

class FakeNode {
  constructor(tag, text = '') {
    this.tagName = tag ? tag.toUpperCase() : '#text';
    this.nodeType = tag ? 1 : 3;
    this._text = String(text);
    this.children = [];
    this.parentElement = null;
    this.attributes = {};
    this.listeners = new Map();
    this.value = '';
    this.checked = this.disabled = this.hidden = this.required = this.selected = false;
    this.className = '';
    this.classList = new ClassList(this);
    this.style = {};
  }
  get isConnected() { return this === body || Boolean(this.parentElement?.isConnected); }
  get textContent() {
    return this.nodeType === 3 ? this._text : this.children.map(c => c.textContent).join('');
  }
  set textContent(value) {
    if (this.nodeType === 3) this._text = String(value);
    else this.replaceChildren(String(value));
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === 'class') this.className = String(v);
  }
  getAttribute(k) { return k === 'class' ? this.className : this.attributes[k] ?? null; }
  append(...items) {
    for (const item of items) {
      if (item == null) throw new Error('DOM append/replaceChildren received null or undefined child');
      const child = item instanceof FakeNode ? item : new FakeNode(null, item);
      child.parentElement = this;
      this.children.push(child);
    }
  }
  replaceChildren(...items) {
    for (const c of this.children) c.parentElement = null;
    this.children = [];
    this.append(...items);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  async dispatch(type, event = {}) {
    for (const fn of this.listeners.get(type) || []) {
      await fn({ target: this, currentTarget: this, preventDefault() {}, ...event });
    }
    // ui.js starts async actions without returning their promises.
    await settle();
  }
  matches(sel) {
    const attr = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    if (attr) {
      const value = this.getAttribute(attr[1]);
      return attr[2] === undefined ? value !== null : value === attr[2];
    }
    if (sel.startsWith('#')) return this.getAttribute('id') === sel.slice(1);
    if (sel.startsWith('.')) return sel.slice(1).split('.').every(cls => this.classList.contains(cls));
    return this.tagName === sel.toUpperCase();
  }
  querySelectorAll(sel) {
    const selectors = sel.split(',').map(s => s.trim());
    const out = [];
    function walk(node) {
      for (const child of node.children) {
        if (child.nodeType !== 1) continue;
        if (selectors.some(s => child.matches(s))) out.push(child);
        walk(child);
      }
    }
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] ?? null; }
}

const body = new FakeNode('body');
const notice = new FakeNode('div');
notice.setAttribute('id', 'notice');
body.append(notice);
globalThis.Node = globalThis.HTMLElement = FakeNode;
globalThis.sessionStorage = globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.document = {
  body,
  documentElement: { dataset: { theme: 'obsidian' } },
  createElement: tag => new FakeNode(tag),
  createTextNode: text => new FakeNode(null, text),
  querySelector: sel => body.querySelector(sel),
  querySelectorAll: sel => body.querySelectorAll(sel),
};

const startTimer = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms, ...args) => {
  const timer = startTimer(fn, ms, ...args);
  if (ms >= 1000) timer.unref();
  return timer;
};

function edit(element, value, type = 'change') {
  element.value = value;
  return element.dispatch(type);
}
"""

_HTTP = """
const requests = [];
function serve(handler) {
  globalThis.fetch = async (url, { method = 'GET', headers = {}, body } = {}) => {
    const request = { url, method, headers, body: body ? JSON.parse(body) : null };
    requests.push(request);
    const response = await handler(request);
    if (!response) throw new Error('Unexpected fetch: ' + method + ' ' + url);
    return response;
  };
}
const ok = data => ({ ok: true, status: 200, json: async () => structuredClone(data) });
const failure = (status, error) => ({ ok: false, status, text: async () => JSON.stringify({ error }) });
"""
