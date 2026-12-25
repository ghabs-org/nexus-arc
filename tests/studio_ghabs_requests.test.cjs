const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("nexus/studio_static/experience.js", "utf8");

function page(item, reply) {
  const elements = new Map(), listeners = {}, posts = [], notices = [];
  const $ = (id) => {
    if (!elements.has(id)) elements.set(id, {
      value: "", textContent: "", innerHTML: "", open: false, focused: false,
      addEventListener() {}, close() {}, focus() { this.focused = true; }, querySelectorAll: () => [],
    });
    return elements.get(id);
  };
  let shown = "";
  const context = vm.createContext({
    $, console, state: { ready: true }, view: () => "inbox", navigator: {}, setInterval() {},
    window: { addEventListener() {} },
    document: { addEventListener: (type, call) => (listeners[type] = call) },
    escapeHtml: (value) => String(value ?? "").replaceAll("<", "&lt;").replaceAll(">", "&gt;"),
    empty: () => "", notify: (text) => notices.push(text), showDetail: (title, html) => (shown = title + html),
    pollRun: async () => {},
    FormData: class { get(name) { return { decision: "approve", notes: "" }[name]; } has() { return true; } },
    api: async (path, body) => {
      if (body) { posts.push([path, body]); return reply; }
      return path.endsWith("/inbox") ? { items: [] } : item;
    },
  });
  vm.runInContext(source.slice(0, source.indexOf("let installPrompt=")), context);
  return { context, $, listeners, posts, notices, html: () => shown };
}

const text = "x".repeat(50000) + " end";
const item = {
  id: "ghabs-1", kind: "ghabs", title: "Change agent <b>", status: "pending", digest: "d", link: null,
  actions: ["approve", "reject"],
  detail: { problem: null, request: {
    project: "sample", created_at: "2026-12-25T10:00:00Z", expires_at: "2026-12-25T11:00:00Z",
    args: {}, context: {},
    before: { spec: { purpose: "Old <i>", model: "gpt-5", kept: 1 } },
    after: { spec: { purpose: text, kept: 1, extra: [] } },
  } },
};

test("A request shows its full content, before and after", async () => {
  const view = page(item);
  await view.context.reviewInbox("ghabs-1");
  const html = view.html();
  assert.ok(html.includes(text));
  assert.ok(html.includes("Old &lt;i>") || html.includes("Old &lt;i&gt;"));
  assert.match(html, /spec › purpose <span class="badge">Changed/);
  assert.match(html, /spec › model <span class="badge">Removed/);
  assert.match(html, /spec › extra <span class="badge">Added/);
  assert.match(html, /spec › kept <span class="badge">Unchanged/);
  assert.match(html, /value="approve"/);
  assert.doesNotMatch(html, /<i>|<b>|Open full controls/);
});

test("Hidden content is announced and cannot be approved", async () => {
  const view = page({ ...item, actions: ["reject"], detail: { ...item.detail, problem: "Part is hidden" } });
  await view.context.reviewInbox("ghabs-1");
  assert.match(view.html(), /role="alert">Part is hidden/);
  assert.match(view.html(), /can only be rejected/);
  assert.doesNotMatch(view.html(), /value="approve"|All of the content is shown/);
});

test("The result of an approval stays visible unless it worked", async () => {
  for (const [status, visible] of [["done", ""], ["changed", "It changed"]]) {
    const view = page(item, { status, message: "It changed" });
    await view.context.reviewInbox("ghabs-1");
    await view.listeners.submit({
      preventDefault() {}, target: { id: "inbox-review-form", querySelector: () => ({}) },
    });
    assert.equal(view.posts[0][0], "/api/workbench/inbox/ghabs-1/review");
    assert.equal(view.posts[0][1].digest, "d");
    assert.deepEqual(view.notices, ["It changed"]);
    assert.equal(view.$("inbox-error").textContent, visible);
    assert.ok(view.$("inbox-refresh").focused);
  }
});

test("The inbox can show only Ghabs requests", () => {
  const index = fs.readFileSync("nexus/studio_static/index.html", "utf8");
  assert.match(index, /<option value="ghabs">Ghabs requests<\/option>/);
});
