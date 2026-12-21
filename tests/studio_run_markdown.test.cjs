const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const studioSource = fs.readFileSync("nexus/studio_static/studio.js", "utf8");
const featuresSource = fs.readFileSync("nexus/studio_static/features.js", "utf8");
const experienceSource = fs.readFileSync("nexus/studio_static/experience.js", "utf8");
const graphSource = fs.readFileSync("nexus/studio_static/graph.js", "utf8");

const escapeHtml = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));

function makeElement(tag) {
  return {
    tagName: tag.toUpperCase(),
    className: "",
    id: "",
    type: "",
    textContent: "",
    innerHTML: "",
    children: [],
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    querySelector() { return makeElement("div"); },
  };
}

function loadRunHelpers(workflows = []) {
  const rendered = [];
  const context = vm.createContext({
    state: { workflows },
    escapeHtml,
    document: { createElement: (tag) => makeElement(tag) },
    $: () => null,
    renderContent(node, text) {
      rendered.push({ node, text });
      node.textContent = text;
    },
  });

  const helperStart = studioSource.indexOf("function formatWorkflowStepValue(");
  const helperEnd = studioSource.indexOf("function updateRunDetail(");
  assert.ok(helperStart >= 0 && helperEnd > helperStart);
  vm.runInContext(studioSource.slice(helperStart, helperEnd), context);

  const mdStart = studioSource.indexOf("function runMarkdown(");
  const mdEnd = studioSource.indexOf("function toggleDetailMaximized(");
  assert.ok(mdStart >= 0 && mdEnd > mdStart);
  vm.runInContext(studioSource.slice(mdStart, mdEnd), context);

  const dupStart = featuresSource.indexOf("function isDuplicateWorkflowJson(");
  const dupEnd = featuresSource.indexOf("const basicRunDetail=updateRunDetail;");
  assert.ok(dupStart >= 0 && dupEnd > dupStart);
  vm.runInContext(featuresSource.slice(dupStart, dupEnd), context);

  return { context, rendered };
}

test("renderRunOutput splits Graph v2 JSON output into ordered markdown sections", () => {
  const { context, rendered } = loadRunHelpers([
    {
      id: "digest",
      document: {
        graph: {
          version: 2,
          nodes: [
            { id: "collect", name: "Collect evidence", kind: "agent" },
            { id: "gate", name: "Human approval", kind: "approval" },
            { id: "draft", name: "Draft summary", kind: "agent" },
          ],
        },
      },
    },
  ]);

  const tableMd = "# Report\n\n| Item | Value |\n| --- | --- |\n| Speed | Fast |";
  const run = {
    kind: "workflow",
    workflow_definition_id: "digest",
    status: "completed",
    task: "Weekly report",
    output: JSON.stringify({
      draft: tableMd,
      collect: "Line 1\nLine 2",
      gate: { approved: true },
      extra: { ok: 1 },
    }),
  };

  const host = makeElement("div");
  context.renderRunOutput(host, run, run.output);

  assert.equal(rendered.length, 4);
  assert.equal(rendered[0].text, "Line 1\nLine 2");
  assert.equal(rendered[1].text, "Approved.");
  assert.equal(rendered[2].text, tableMd);
  assert.equal(rendered[3].text, '```json\n{\n  "ok": 1\n}\n```');
  assert.equal(host.children[0].className, "run-step-index");
  assert.equal(host.children[0].children.length, 4);
  assert.equal(host.children[0].children[0].textContent, "1. Collect evidence");
  assert.equal(host.children[0].children[1].textContent, "2. Human approval");
  assert.equal(host.children[0].children[2].textContent, "3. Draft summary");
  assert.equal(host.children[0].children[3].textContent, "4. extra");

  const exported = context.runMarkdown(run);
  assert.match(exported, /## 1\. Collect evidence\n\nLine 1\nLine 2/);
  assert.match(exported, /## 2\. Human approval\n\nApproved\./);
  assert.match(exported, /\| Item \| Value \|/);
  assert.doesNotMatch(exported, /\\n/);
});

test("renderRunOutput and runMarkdown unwrap JSON-encoded string workflow output", () => {
  const { context, rendered } = loadRunHelpers([]);
  const run = {
    kind: "workflow",
    workflow_definition_id: "simple",
    status: "completed",
    task: "Summarize",
    output: JSON.stringify("## Summary\n\nFirst line\nSecond line"),
  };

  const host = makeElement("div");
  context.renderRunOutput(host, run, run.output);
  assert.equal(rendered.length, 1);
  assert.equal(rendered[0].text, "## Summary\n\nFirst line\nSecond line");

  const exported = context.runMarkdown(run);
  assert.match(exported, /## Summary\n\nFirst line\nSecond line/);
  assert.doesNotMatch(exported, /\\n/);
});

test("isDuplicateWorkflowJson hides only exact duplicate JSON structured_content parts", () => {
  const { context } = loadRunHelpers([]);
  const data = { draft: "Line 1\nLine 2", score: 5 };
  const run = { kind: "workflow", output: JSON.stringify(data) };

  assert.equal(context.isDuplicateWorkflowJson(run, { type: "json", data }), true);
  assert.equal(context.isDuplicateWorkflowJson(run, { type: "json", data: { different: true } }), false);
  assert.equal(context.isDuplicateWorkflowJson(run, { type: "artifact", artifact_id: "a1", revision: 1 }), false);
  assert.equal(context.isDuplicateWorkflowJson({ kind: "chat", output: JSON.stringify(data) }, { type: "json", data }), false);
});

test("experience.js renders inbox results as markdown and graph.js refreshes inbox/runs on gate decision", () => {
  assert.match(experienceSource, /id="inbox-run-output" class="message-body review-copy"/);
  assert.match(experienceSource, /renderRunOutput\(inboxOutput,run,fallback\)/);
  assert.match(graphSource, /refreshInbox\(\)\.catch/);
  assert.match(graphSource, /controls\.forEach\(item=>item\.disabled=true\)/);
});
