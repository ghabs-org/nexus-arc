const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
function load() {
  const context = {
    document: { addEventListener() {} },
    $: () => ({}),
    escapeHtml: (value) => String(value).replaceAll("<", "&lt;"),
    state: { workflows: [{ id: "check" }] },
  };
  vm.runInNewContext(
    fs.readFileSync("nexus/studio_static/mission.js", "utf8"),
    context,
  );
  return context;
}
test("revision comparison includes added, changed and removed fields with escaped values", () => {
  const { revisionDiff } = load();
  const changes = revisionDiff(
    { nodes: [{ name: "<old>", gone: true }] },
    { nodes: [{ name: "new", extra: false }] },
  );
  assert.match(changes, /nodes.0.name/);
  assert.match(changes, /gone/);
  assert.match(changes, /extra/);
  assert.ok(!changes.includes("<old>"));
  assert.equal(revisionDiff({ x: 1 }, { x: 1 }), "");
});
test("dry run requests only a read-only plan and escapes workflow fields", async () => {
  const context = load();
  const requests = [];
  context.featureApi = async (...args) => {
    requests.push(args);
    return {
      valid: true,
      plan: [{ id: "<script>", reason: "Approval required" }],
      flow: [],
    };
  };
  context.showDetail = (_, html) => {
    context.html = html;
  };
  await context.simulateWorkflow("check");
  assert.deepEqual(requests, [["workflows/check/simulate"]]);
  assert.match(context.html, /Approval required/);
  assert.ok(!context.html.includes("<script>"));
});
test("diagnostics offer recovery advice without copying raw errors", () => {
  const { diagnosis } = load();
  assert.match(diagnosis({ error: "429" }), /quota/);
  assert.match(diagnosis({ error: "expired OAuth" }), /authorization/);
  assert.doesNotMatch(
    diagnosis({ error: "timeout private content" }),
    /private content/,
  );
});
