const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("nexus/studio_static/workbench.js", "utf8");
const start = source.indexOf("function retentionDays(form)");
const listener = source.split("\n").find((line) => line.includes('closest?.("#wb-retention-form")'));
const code = source.slice(start, source.indexOf("function renderUsage(data)", start)) + listener;

function load(replies) {
  const save = { disabled: true };
  const form = { elements: { days: { value: "" } }, querySelector: () => save };
  const nodes = {
    "wb-retention-form": form,
    "wb-retention-status": {},
    "wb-retention-preview": {},
  };
  const calls = [];
  const listeners = {};
  const context = {
    wb: {},
    $: (id) => nodes[id],
    wbCount: (value) => String(value),
    document: { addEventListener: (type, run) => (listeners[type] = run) },
    api: async (...args) => {
      calls.push(args);
      return replies.shift();
    },
  };
  vm.runInNewContext(code, context);
  return { context, form, save, nodes, calls, listeners };
}
const setting = { days: 90, revision: 3, starts_at: null, can_edit: true };

test("Save stays off until this number of days has been previewed", async () => {
  const page = load([
    { remove: 4, kinds: { chat: 3, build: 1 }, oldest: "2026-01-02T00:00:00Z", still_used: 2 },
    { ...setting, days: 30, revision: 4 },
  ]);
  page.context.renderRetention(setting);
  assert.equal(page.form.elements.days.value, 90);
  assert.equal(page.save.disabled, true);

  page.form.elements.days.value = "30";
  await page.context.submitRetention(page.form, "preview");
  assert.equal(page.calls[0][0], "/api/workbench/retention/preview?days=30");
  assert.match(page.nodes["wb-retention-preview"].textContent, /removes 4 runs.*3 chat, 1 build.*2 older runs stay/);
  assert.equal(page.save.disabled, false);

  page.listeners.input({ target: { closest: () => page.form } });
  assert.equal(page.save.disabled, true, "another number needs its own preview");

  await page.context.submitRetention(page.form, "save");
  assert.deepEqual({ ...page.calls[1][1] }, { revision: 3, days: 30 });
  assert.match(page.nodes["wb-retention-status"].textContent, /after 30 days/);
});

test("An empty number keeps every run", async () => {
  const page = load([{ remove: 0, kinds: {}, oldest: null, still_used: 0 }, { ...setting, days: null }]);
  page.context.renderRetention({ ...setting, days: null, can_edit: false });
  assert.equal(page.form.hidden, true);
  assert.match(page.nodes["wb-retention-status"].textContent, /All finished runs are kept/);
  await page.context.submitRetention(page.form, "preview");
  assert.equal(page.nodes["wb-retention-preview"].textContent, "Every run is kept.");
  await page.context.submitRetention(page.form, "save");
  assert.equal(page.calls[1][1].days, null);
});

test("The first removal date is shown while the notice period runs", () => {
  const page = load([]);
  page.context.renderRetention({ ...setting, starts_at: "2999-01-01T00:00:00Z" });
  assert.match(page.nodes["wb-retention-status"].textContent, /first removal is on/);
});
