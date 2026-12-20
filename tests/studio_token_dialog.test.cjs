const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const workbenchSource = fs.readFileSync("nexus/studio_static/workbench.js", "utf8");
const studioCss = fs.readFileSync("nexus/studio_static/studio.css", "utf8");

const escapeHtml = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));

function loadDialogHelper({ clipboard, selection }) {
  const appended = [];
  const existing = [];
  const timers = [];

  function makeClassList() {
    const classes = new Set();
    return {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    };
  }

  function makeElement(tag) {
    const attrs = new Map();
    const el = {
      tagName: tag.toUpperCase(),
      className: "",
      textContent: "",
      innerHTML: "",
      isConnected: true,
      focused: false,
      modalOpened: false,
      classList: makeClassList(),
      children: new Map(),
      onclick: null,
      onclose: null,
      setAttribute(name, value) { attrs.set(name, String(value)); },
      getAttribute(name) { return attrs.get(name); },
      focus() { this.focused = true; },
      showModal() { this.modalOpened = true; },
      close() {
        this.modalOpened = false;
        if (typeof this.onclose === "function") this.onclose();
      },
      remove() {
        this.isConnected = false;
        const idx = appended.indexOf(this);
        if (idx >= 0) appended.splice(idx, 1);
      },
      querySelector(selector) {
        if (!this.children.has(selector)) this.children.set(selector, makeElement("div"));
        return this.children.get(selector);
      },
    };
    return el;
  }

  const context = vm.createContext({
    escapeHtml,
    document: {
      querySelectorAll(selector) {
        return selector === ".token-reveal-dialog" ? existing.slice() : [];
      },
      createElement(tag) {
        return makeElement(tag);
      },
      createRange() {
        return {
          selectedNode: null,
          selectNodeContents(node) { this.selectedNode = node; },
        };
      },
      body: {
        append(node) {
          node.isConnected = true;
          appended.push(node);
        },
      },
    },
    navigator: clipboard ? { clipboard } : {},
    window: {
      getSelection: selection ? () => selection : () => null,
    },
    setTimeout(fn, delay) {
      const id = timers.length + 1;
      timers.push({ id, fn, delay, cleared: false });
      return id;
    },
    clearTimeout(id) {
      const entry = timers.find((item) => item.id === id);
      if (entry) entry.cleared = true;
    },
  });

  const fnStart = workbenchSource.indexOf("function showCreatedTokenDialog(");
  const fnEnd = workbenchSource.indexOf('document.addEventListener("submit"', fnStart);
  assert.ok(fnStart >= 0 && fnEnd > fnStart, "showCreatedTokenDialog helper must exist");
  vm.runInContext(workbenchSource.slice(fnStart, fnEnd), context);

  return {
    context,
    appended,
    existing,
    timers,
  };
}

test("workbench.js uses showCreatedTokenDialog instead of inline raw token text", () => {
  assert.match(workbenchSource, /function showCreatedTokenDialog\(made,trigger\)/);
  assert.match(workbenchSource, /if\(form\.id==="wb-token-form"\)\{[\s\S]*showCreatedTokenDialog\(made,button\)/);
  assert.doesNotMatch(workbenchSource, /Copy this token now; it is not shown again:\s*\$\{made\.token\}/);
  assert.doesNotMatch(workbenchSource, /wb-token-new"\)\.textContent=`[^`]*\$\{made\.token\}/);
});

test("studio.css defines token reveal dialog styles", () => {
  assert.match(studioCss, /\.token-reveal-dialog\{/);
  assert.match(studioCss, /\.token-reveal-head\{/);
  assert.match(studioCss, /\.token-reveal-meta\{/);
  assert.match(studioCss, /\.token-reveal-box\{/);
  assert.match(studioCss, /\.token-reveal-value\{/);
  assert.match(studioCss, /\.token-copy-btn\{/);
  assert.match(studioCss, /\.token-copy-status\.is-fallback\{/);
  assert.match(studioCss, /\.token-reveal-actions\{/);
});

test("showCreatedTokenDialog renders token safely, copies exact value, and scrubs on close", async () => {
  const copied = [];
  const { context, appended, timers } = loadDialogHelper({
    clipboard: {
      async writeText(value) { copied.push(value); },
    },
    selection: null,
  });

  let triggerFocused = false;
  const trigger = { isConnected: true, focus() { triggerFocused = true; } };
  const token = "nxs_abcdef012345_secretValueXYZ";
  const dialog = context.showCreatedTokenDialog(
    {
      name: "<script>alert(1)</script> CI Token",
      role: "builder",
      expires_at: "2027-01-15T12:00:00+00:00",
      token,
    },
    trigger
  );

  assert.equal(appended.length, 1);
  assert.equal(dialog.className, "token-reveal-dialog");
  assert.equal(dialog.modalOpened, true);
  assert.equal(dialog.getAttribute("aria-labelledby"), "token-reveal-title");
  assert.equal(dialog.getAttribute("aria-describedby"), "token-reveal-warning");
  assert.ok(dialog.innerHTML.includes("&lt;script&gt;alert(1)&lt;/script&gt; CI Token"));
  assert.ok(!dialog.innerHTML.includes(token), "token must not be interpolated into innerHTML");

  const code = dialog.querySelector(".token-reveal-value");
  const copyBtn = dialog.querySelector(".token-copy-btn");
  const status = dialog.querySelector(".token-copy-status");
  assert.equal(code.textContent, token);
  assert.equal(copyBtn.focused, true);

  await copyBtn.onclick();
  assert.deepEqual(copied, [token]);
  assert.equal(copyBtn.textContent, "Copied");
  assert.equal(status.textContent, "Token copied to clipboard.");
  assert.equal(status.classList.contains("is-fallback"), false);
  assert.equal(timers.length, 1);

  dialog.querySelector("[data-token-done]").onclick();
  assert.equal(timers[0].cleared, true);
  assert.equal(code.textContent, "");
  assert.equal(appended.length, 0);
  assert.equal(triggerFocused, true);
});

test("showCreatedTokenDialog selects token node when clipboard API fails", async () => {
  let selectedNode = null;
  const { context } = loadDialogHelper({
    clipboard: {
      async writeText() { throw new Error("Permission denied"); },
    },
    selection: {
      selectAllChildren(node) { selectedNode = node; },
    },
  });

  const dialog = context.showCreatedTokenDialog(
    { name: "Local CLI", role: "viewer", token: "nxs_112233445566_fallbackSecret" },
    null
  );

  const code = dialog.querySelector(".token-reveal-value");
  const copyBtn = dialog.querySelector(".token-copy-btn");
  const status = dialog.querySelector(".token-copy-status");

  await copyBtn.onclick();
  assert.equal(selectedNode, code);
  assert.equal(copyBtn.textContent, "Token selected");
  assert.equal(status.classList.contains("is-fallback"), true);
  assert.match(status.textContent, /Clipboard access was blocked/);
});
