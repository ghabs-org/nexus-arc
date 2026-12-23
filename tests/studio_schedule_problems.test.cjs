const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const operations = fs.readFileSync("nexus/studio_static/operations.js", "utf8");
const start = operations.indexOf("function scheduleProblem(problem)");
const code = operations.slice(start, operations.indexOf("async function runEvaluation(", start));

async function show(reply) {
  const root = { innerHTML: "", replaceChildren() { this.innerHTML = ""; } };
  const context = {
    library: { kind: "schedules" },
    $: () => root,
    api: async () => reply,
    badge: (text) => `<b>${text}</b>`,
    escapeHtml: (text) => String(text).replace(/</g, "&lt;"),
  };
  vm.runInNewContext(code, context);
  await context.refreshOperationResults();
  return root.innerHTML;
}
const problem = {
  id: "digest", name: "<i>Digest", late: true, code: "inactive",
  due_at: "2026-12-23T16:00:00+00:00", message: "Resource is inactive <x>",
};

test("A schedule that could not start is listed first with its reason", async () => {
  const html = await show({ items: [{ id: "other", next_run_at: null }], problems: [problem] });
  assert.ok(html.indexOf("Did not start on") < html.indexOf("other"));
  assert.match(html, /Needs attention/);
  assert.match(html, /Resource is inactive &lt;x>/);
  assert.ok(!html.includes("<i>Digest"));

  const only = await show({ items: [], problems: [{ ...problem, late: false }] });
  assert.match(only, /Cannot start on/);
  assert.doesNotMatch(only, /No schedule occurrences yet/);
});

test("Without problems the activity list is unchanged", async () => {
  assert.match(await show({ items: [], problems: [] }), /No schedule occurrences yet/);
  assert.match(await show({ items: [] }), /No schedule occurrences yet/);
});

test("The approval inbox names scheduled runs", () => {
  const page = fs.readFileSync("nexus/studio_static/experience.js", "utf8");
  const index = fs.readFileSync("nexus/studio_static/index.html", "utf8");
  assert.match(page, /schedule:"Scheduled run"/);
  assert.match(index, /<option value="schedule">Scheduled runs<\/option>/);
});
