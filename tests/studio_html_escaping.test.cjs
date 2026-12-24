"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { trusted, unescaped } = require("./studio_html_templates.cjs");

const directory = path.join(__dirname, "../nexus/studio_static");
// Functions whose result was checked by hand. Prefer escapeHtml over adding one here.
const REVIEWED = [
  "resolved", // theme.js: only "light" or "dark"
];

function findings(scripts) {
  const sources = new Map(Object.entries(scripts)), known = trusted(sources, REVIEWED);
  return [...sources].flatMap(([name, source]) =>
    unescaped(source, known(name)).map((item) => `${name}:${item.line} \${${item.code}}`));
}
const codes = (source) => findings({ "a.js": source }).map((item) => item.replace(/^a\.js:\d+ /, ""));

test("every value placed in an HTML template is escaped", () => {
  const scripts = Object.fromEntries(fs.readdirSync(directory).filter((name) => name.endsWith(".js"))
    .map((name) => [name, fs.readFileSync(path.join(directory, name), "utf8")]));
  assert.deepEqual(findings(scripts), [], "Wrap these values in escapeHtml(…)");
});

test("the check reports raw values wherever they are nested", () => {
  assert.deepEqual(codes("x.innerHTML=`<p>${item.name}</p>`"), ["${item.name}"]);
  assert.deepEqual(codes("x=`<ul>${items.map(i=>`<li>${i.name}</li>`).join('')}</ul>`"), ["${i.name}"]);
  assert.deepEqual(codes("x=`<p>${ok?escapeHtml(a):b.text}</p>`"), ['${ok?escapeHtml(a):b.text}']);
  assert.deepEqual(codes("x=`<p title=\"${a.title}\">${escapeHtml(a.text)}</p>`"), ["${a.title}"]);
  assert.deepEqual(codes("function row(i){return i.name;}\nx=`<p>${row(i)}</p>`"), ["${row(i)}"]);
  assert.deepEqual(codes("let part='';part+=i.name;x=`<p>${part}</p>`"), ["${part}"]);
});

test("the check accepts escaped values, constants, counts and safe builders", () => {
  assert.deepEqual(codes("x=`<p>${escapeHtml(a.name)} ${items.length} ${a?\"yes\":'no'} ${n.toFixed(2)}</p>`"), []);
  assert.deepEqual(codes("function row(i){return `<li>${escapeHtml(i.name)}</li>`;}\nx=`<ul>${items.map(row).join(\"\")}</ul>`"), []);
  assert.deepEqual(codes("const text=`${a.name} finished`;notify(text);"), []);
});
