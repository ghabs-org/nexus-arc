"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = (name) => fs.readFileSync(path.join(__dirname, "../nexus/studio_static", name), "utf8");

test("a quiet run is polled less often, a changing or hidden one as before", () => {
  const source = /function runPollDelay\(.*\n/.exec(read("studio.js"))[0];
  const delay = vm.runInNewContext(`${source};runPollDelay`);
  assert.equal(delay(0, false), 750);
  assert.equal(delay(20000, false), 2000);
  assert.equal(delay(600000, false), 5000);
  assert.equal(delay(0, true), 4000);
  assert.equal(delay(600000, true), 5000);
});

for (const [mode, expected] of [["desktop", []], ["team", ["linkedin", "x", "meta", "account"]]]) {
  test(`${mode} mode asks for shared sign-in settings only when a sign-in service exists`, () => {
    const source = read("integrations.js"), start = source.indexOf("function renderIntegrationCatalog(){");
    const asked = [], element = { value: "", set innerHTML(value) {}, textContent: "" };
    vm.runInNewContext(`${source.slice(start, source.indexOf("\nasync function refreshIntegrationCatalog"))};renderIntegrationCatalog()`, {
      $: () => element, state: { mode }, integrations: { items: [] }, escapeHtml: String,
      renderSocialApp: async (provider) => asked.push(provider),
      renderLinkedInConnection: async () => asked.push("account"),
    });
    assert.deepEqual(asked, expected);
  });
}
