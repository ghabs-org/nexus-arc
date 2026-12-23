const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("nexus/studio_static/experience.js", "utf8");
const start = source.indexOf("async function startConnectionGuide(");
const code = source.slice(start, source.indexOf("const GUIDE_VERSION", start));

function load() {
  const page = { saved: [], html: "", handlers: {} };
  const context = {
    connectionGuide: {},
    guideServices: { github: "GitHub", telegram: "Telegram", slack: "Slack" },
    guideAccountHelp: () => "",
    library: { kind: "prompts" },
    inputField: (name) => `<input name="${name}">`,
    escapeHtml: String,
    notify() {},
    showDetail: (_title, html) => { page.html = html; },
    $: () => ({ textContent: "" }),
    document: { addEventListener: (name, run) => { page.handlers[name] = run; } },
    FormData: class { constructor(form) { return new Map(form.values); } },
    api: async (path, payload) => {
      page.saved.push(payload);
      return { id: "one", name: payload.name, data: payload.data };
    },
  };
  vm.runInNewContext(code, context);
  page.open = context.startConnectionGuide;
  page.save = async (type, values) => {
    const target = {
      id: "connection-guide-form", dataset: { type }, values: Object.entries(values), querySelector: () => ({}),
    };
    await page.handlers.submit({ target, preventDefault() {} });
    return JSON.parse(JSON.stringify(page.saved.at(-1).data));
  };
  return page;
}

test("Only messaging connections offer to send, and it starts unticked", async () => {
  const page = load();
  await page.open("telegram");
  assert.match(page.html, /<input type="checkbox" name="allow_send"> Allow sending messages/);
  await page.open("github");
  assert.ok(!page.html.includes("allow_send"));
});

test("Sending is saved only when it is ticked", async () => {
  const page = load();
  const values = { name: "Telegram", token_env: "TELEGRAM_BOT_TOKEN", channel: "1", credential_scope: "service" };
  const quiet = await page.save("telegram", values);
  assert.deepEqual(quiet.actions, ["status"]);
  const sending = await page.save("telegram", { ...values, allow_send: "on" });
  assert.deepEqual(sending.actions, ["status", "send"]);
  assert.equal(sending.enabled, false);
  assert.ok(!("allow_send" in sending));
  const git = await page.save("github", { name: "Git", repo: "a/b", allow_send: "on" });
  assert.deepEqual(git.actions, ["list_issues"]);
});
