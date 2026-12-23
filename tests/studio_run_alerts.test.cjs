const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("nexus/studio_static/workbench.js", "utf8");
const start = source.indexOf("function renderAlerts(data)");
const code = source.slice(start, source.indexOf("function retentionDays(form)", start));

function load(reply) {
  const boxes = ["approval", "failed", "completed"].map((value) => ({ value, checked: false }));
  const testButton = { disabled: false };
  const connector = { value: "", innerHTML: "" };
  const form = {
    elements: { connector_id: connector, remind_hours: { value: "" } },
    querySelectorAll: () => boxes,
    querySelector: () => testButton,
  };
  const nodes = { "wb-alerts-form": form, "wb-alerts-status": {} };
  const calls = [], notices = [];
  const context = {
    wb: {},
    $: (id) => nodes[id],
    notify: (text) => notices.push(text),
    escapeHtml: (text) => String(text).replace(/</g, "&lt;"),
    api: async (...args) => { calls.push(args); return reply; },
  };
  vm.runInNewContext(code, context);
  return { context, form, boxes, connector, testButton, status: nodes["wb-alerts-status"], calls, notices };
}
const phone = { id: "phone", name: "<b>My phone", service: "Telegram" };
const setting = { connector_id: "", events: ["failed"], revision: 2, connections: [phone], problem: null, remind_hours: 4 };

test("Alerts are off until a connection is chosen and saved", async () => {
  const page = load({ ...setting, connector_id: "phone", events: ["approval", "failed"], revision: 3 });
  page.context.renderAlerts(setting);
  assert.equal(page.status.textContent, "Alerts are off.");
  assert.equal(page.testButton.disabled, true);
  assert.ok(!page.connector.innerHTML.includes("<b>"));
  assert.deepEqual(page.boxes.map((box) => box.checked), [false, true, false]);

  page.connector.value = "phone";
  assert.equal(page.form.elements.remind_hours.value, "4");
  page.form.elements.remind_hours.value = "1";
  page.boxes[0].checked = true;
  await page.context.submitAlerts(page.form, "save");
  assert.equal(page.calls[0][0], "/api/workbench/runalerts/save");
  assert.deepEqual(JSON.parse(JSON.stringify(page.calls[0][1])), {
    revision: 2, connector_id: "phone", events: ["approval", "failed"], remind_hours: 1,
  });
  assert.match(page.status.textContent, /go to .*My phone \(Telegram\)/);
  assert.equal(page.testButton.disabled, false);

  await page.context.submitAlerts(page.form, "test");
  assert.equal(page.calls[1][0], "/api/workbench/runalerts/test");
});

test("The panel says what is missing", () => {
  const page = load();
  page.context.renderAlerts({ ...setting, connections: [] });
  assert.match(page.status.textContent, /edit a saved one and add send to its allowed actions/);
  page.context.renderAlerts({ ...setting, connector_id: "gone" });
  assert.match(page.status.textContent, /no longer available/);
  assert.equal(page.connector.value, "");
  page.context.renderAlerts({ ...setting, connector_id: "phone", problem: "The last alert could not be confirmed." });
  assert.equal(page.status.textContent, "The last alert could not be confirmed.");
});
