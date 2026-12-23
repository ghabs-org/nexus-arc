"use strict";

function revisionDiff(current, saved) {
  if (!current) return "";
  const changes = [];
  function visit(a, b, path) {
    if (a === b) return;
    if (a && b && typeof a === "object" && typeof b === "object") {
      for (const key of new Set([...Object.keys(a), ...Object.keys(b)]))
        visit(a[key], b[key], path ? path + "." + key : key);
    } else
      changes.push(
        path +
          " · " +
          (JSON.stringify(a) ?? "absent") +
          " → " +
          (JSON.stringify(b) ?? "absent"),
      );
  }
  visit(current, saved, "");
  return changes.length
    ? `<h4>Current → saved</h4><pre class="workbench-output">${escapeHtml(changes.join("\n"))}</pre>`
    : "";
}

function diagnosis(run) {
  const message = String(run.error || "");
  for (const [pattern, advice] of [
    [/budget|spend/i, "Review usage and limits before starting another run."],
    [
      /401|403|credential|oauth|authenticat/i,
      "Check the account and renew connector or provider authorization.",
    ],
    [
      /429|rate.limit|quota/i,
      "Wait for quota recovery or review the fallback order in Controls.",
    ],
    [
      /timeout|timed out/i,
      "Check the slowest step and verify external effects before increasing its timeout.",
    ],
    [
      /notify|notification/i,
      "Check the rule, workflow ID and pinned connector revision in Mission Control.",
    ],
    [
      /schema|validation/i,
      "Compare the preceding output with this step’s input schema.",
    ],
  ])
    if (pattern.test(message)) return advice;
  return "Inspect the last recorded step and verify any external actions before retrying.";
}

async function attachDebugger(section, form, plan, run) {
  section.querySelector("summary").textContent = "Step debugger and recovery";
  const failed = plan.steps.find((s) => s.status === "failed");
  const candidate =
    failed ||
    (["failed", "interrupted"].includes(run.status) &&
      plan.steps.find((s) => !s.has_output && s.status !== "skipped"));
  if (candidate) {
    form.elements.step_id.value = candidate.id;
    form.querySelector("button[type=submit]").textContent =
      "Re-run as new workflow";
    section.open = true;
  }
  const panel = document.createElement("div");
  section.append(panel);
  const traces = await api(
    "/api/workbench/traces/" + encodeURIComponent(run.id),
  ).catch(() => null);
  if (!section.isConnected) return;
  const outputs = new Map(
    plan.steps.map((step) => [step.id, step.output_preview]),
  );
  panel.innerHTML =
    (candidate
      ? `<p>${escapeHtml(diagnosis(run))} Use Retry and continue to resume a checkpoint when available. Starting a new run may repeat work.</p>`
      : "") +
    (traces ? "" : "<p>Timing unavailable.</p>") +
    plan.steps
      .map((step, i) => {
        const trace = traces?.nodes?.find(
          (t) => t.node_id === step.id || t.node_id === "root/" + step.id,
        );
        const inputs = step.dependencies?.length
          ? step.dependencies
              .map(
                (id) =>
                  id +
                  " · " +
                  (id === "START"
                    ? run.task
                    : outputs.get(id) || "No saved output"),
              )
              .join("\n")
          : i && plan.format === "yaml"
            ? plan.steps[i - 1].output_preview
            : run.task;
        return `<details class="arc-capability"><summary>${escapeHtml(i + 1)}. ${escapeHtml(step.name)} · ${escapeHtml(trace?.status || step.status)} ${trace ? Number(trace.duration_seconds).toFixed(2) + " s" : ""}</summary>
        ${step.route ? `<p>Decision · ${escapeHtml(step.route)}</p>` : ""}
        ${trace?.duration_seconds > 30 ? "<p>Review this step’s latency and retry count before increasing timeouts.</p>" : ""}
        ${step.input_preview !== undefined ? `<h4>Resolved input</h4><pre class="workbench-output">${escapeHtml(step.input_preview)}</pre>` : ""}
        <h4>Task or upstream output</h4><pre class="workbench-output">${escapeHtml(inputs)}</pre>
        <h4>Output preview</h4><pre class="workbench-output">${escapeHtml(step.output_preview || "No saved output")}</pre>
        <button type="button" class="secondary" data-restart="${escapeHtml(i)}">Select starting step</button></details>`;
      })
      .join("");
  panel.querySelectorAll("[data-restart]").forEach(
    (b) =>
      (b.onclick = () => {
        form.elements.step_id.value = plan.steps[Number(b.dataset.restart)].id;
        form.elements.step_id.focus();
      }),
  );
}

function connectorRow(c, i) {
  const button = (mode, label) =>
    `<button type="button" class="secondary" data-probe="${escapeHtml(i)}" value="${escapeHtml(mode)}">${escapeHtml(label)}</button>`;
  return `<article class="library-row"><div><strong>${escapeHtml(c.name)}</strong>
  <p>${escapeHtml(c.issues.join(", ") || "Local checks passed")}</p>
  ${c.status ? `<p>Last probe · ${escapeHtml(c.status)} · ${escapeHtml(new Date(c.checked).toLocaleString())}</p>` : ""}
  <div class="card-actions">${c.action ? button("check", "Check now") : ""}${c.watching ? button("stop", "Stop checks") : c.action ? button("watch", "Check every 5 min") : ""}</div></div></article>`;
}

async function missionControl() {
  showDetail(
    "Mission Control",
    '<div id="mission-body" aria-live="polite">Checking workspace…</div>',
  );
  const host = $("mission-body");
  const [runs, center, schedules, connectors, usage, policy, spend] =
    await Promise.all(
      [
        "/api/runs",
        "/api/notification-center",
        "/api/catalog/schedules",
        "/api/studio/connector-health",
        "/api/workbench/usage",
        "/api/studio/workflow-policy",
        "/api/workbench/spendlimits",
      ].map((path) => api(path).catch(() => null)),
    );
  if (!host.isConnected) return;
  const open = (runs?.items || []).filter((r) =>
    ["queued", "running", "waiting", "failed", "interrupted"].includes(
      r.status,
    ),
  );
  const groups = usage?.breakdown || [];
  const totals = groups.filter((g) => g.dimension === "provider");
  const sum = (k) => totals.reduce((n, g) => n + g[k], 0);
  const resource = (list, key) =>
    list
      ? list.items
          .filter((x) => !x.archived)
          .map(
            (x) =>
              `<p>${escapeHtml(x.name || x.id)} · ${x.data?.enabled === false ? "Disabled" : x.data?.enabled ? "Enabled" : "Check settings"}</p>`,
          )
          .join("") || "None saved"
      : escapeHtml(key) + " unavailable";
  host.innerHTML = `<div class="card-actions"><button class="secondary" id="mission-refresh">Refresh</button>${["inbox", "schedules", "connectors", "providers"].map((key) => `<a href="#${escapeHtml(key)}">${escapeHtml(key)}</a>`).join("")}</div>
    <h3>Recent runs</h3><small>Snapshot of up to 100 visible runs</small><p>${escapeHtml(runs ? ["running", "queued", "waiting", "failed", "interrupted"].map((s) => open.filter((r) => r.status === s).length + " " + s).join(" · ") : "Runs unavailable")}</p>
    ${open.map((r) => `<article class="library-row"><div><strong>${escapeHtml(r.workflow_id || r.agent_id || r.kind)}</strong> · ${escapeHtml(r.status)} ${r.awaiting_approval?.length ? " · Approval required" : ""}<p>${escapeHtml(String(r.task || "").slice(0, 100))}</p>${r.status === "failed" ? escapeHtml(diagnosis(r)) : ""}${r.fallback_from ? "Fallback from " + escapeHtml(r.fallback_from) : ""}${(r.attempts || []).map((a) => `<p>${escapeHtml(a.provider)} · ${escapeHtml(a.reason)}</p>`).join("")}</div><button class="secondary" data-run="${escapeHtml(r.id)}">Inspect</button></article>`).join("")}
    <details class="arc-capability"><summary>Schedules and connector configuration</summary><h4>Schedules</h4>${resource(schedules, "Schedules")}<h4>Connectors</h4>${connectors ? connectors.items.map(connectorRow).join("") || "None saved" : "Unavailable"}<p>Local checks include setup and delegated OAuth status. Read probes use the selected connector and your account. Changing its revision stops recurring checks.</p></details>
    <details class="arc-capability"><summary>Usage and budgets · 30 days</summary>
    ${
      usage
        ? `<p>${escapeHtml(sum("tokens").toLocaleString())} reported tokens · $${sum("usd").toFixed(4)} estimated · ${escapeHtml(sum("unknown"))} unpriced calls</p>${[
            "provider",
            "agent",
            "workflow_id",
          ]
            .map(
              (key) =>
                `<h4>${escapeHtml(key === "workflow_id" ? "Workflow" : key)}</h4>` +
                groups
                  .filter((g) => g.dimension === key)
                  .sort((a, b) => b.seconds - a.seconds)
                  .map(
                    (g) =>
                      `<p>${escapeHtml(g.name)} · ${escapeHtml(g.calls)} calls · ${escapeHtml(g.tokens)} tokens · $${g.usd.toFixed(4)} priced · ${escapeHtml(g.unknown)} unknown · ${g.seconds.toFixed(1)} s${g.seconds / g.calls > 30 ? " · Review model latency and prompt length" : ""}</p>`,
                  )
                  .join(""),
            )
            .join("")}`
        : "Usage unavailable for this account."
    }
    ${spend?.workspace ? `<h4>Workspace · ${escapeHtml(spend.month)}</h4><p>$${Number(spend.workspace.spent_usd).toFixed(2)} estimated · ${Number(spend.workspace.unknown_calls)} unpriced calls · ${spend.workspace.limit_usd == null ? "Uncapped" : "$" + Number(spend.workspace.limit_usd) + " limit"}</p>` : ""}
    <h4>Operator run limits</h4>${
      policy
        ? escapeHtml(
            Object.entries(policy.run_limits || {})
              .map(([k, v]) => k + " " + v)
              .join(" · ") || "No additional limits",
          )
        : "Unavailable"
    }</details>
    <h3>Notification center</h3>${center?.enabled && !center.running ? "<p>Local notification worker inactive. Check the scheduler.</p>" : ""}${escapeHtml(center?.reason || (!center ? "Status unavailable" : ""))}
    ${(center?.rules || []).map((r) => `<p>${escapeHtml(r.id)} · ${escapeHtml(r.mode)} · ${r.ready ? "Binding verified" : r.state === "initializing" ? "Waiting for scheduler" : "Check connector or revision"}</p>`).join("")}
    ${(center?.deliveries || [])
      .map(
        (
          d,
          i,
        ) => `<article class="library-row"><div><strong>${escapeHtml(d.rule)} · ${escapeHtml(d.status)}</strong><p>${escapeHtml(d.text)}</p><small>${escapeHtml(d.updated_at)}</small>
    ${d.status === "uncertain" ? `<div class="card-actions"><button data-review="${escapeHtml(i)}" value="acknowledge">Acknowledge</button><button data-review="${escapeHtml(i)}" value="retry">Retry delivery</button></div>` : ""}</div></article>`,
      )
      .join("")}`;
  $("mission-refresh").onclick = missionControl;
  host.querySelectorAll("[data-probe]").forEach(
    (b) =>
      (b.onclick = async () => {
        const c = connectors.items[b.dataset.probe];
        if (
          b.value !== "stop" &&
          !confirm(
            `Run the saved ${c.action} check on ${c.name}${b.value === "watch" ? " now and every five minutes" : ""}?`,
          )
        )
          return;
        b.disabled = true;
        try {
          await featureApi("connector-health/" + encodeURIComponent(c.id), {
            mode: b.value,
            revision: c.revision,
          });
          if (host.isConnected) {
            await missionControl();
            const details = $("mission-body")?.querySelector("details");
            if (details) details.open = true;
          }
        } catch (error) {
          b.disabled = false;
          notify(error.message);
        }
      }),
  );
  host
    .querySelectorAll("a")
    .forEach((a) => (a.onclick = () => $("detail").close()));
  host.querySelectorAll("[data-review]").forEach(
    (b) =>
      (b.onclick = async () => {
        const { rule, event, updated_at } = center.deliveries[b.dataset.review];
        const retry = b.value === "retry";
        if (
          !confirm(
            retry
              ? "Have you verified the message is missing? A retry could duplicate a delivered message."
              : "Mark reviewed without sending another message?",
          )
        )
          return;
        b.disabled = true;
        try {
          await api("/api/notification-center", {
            rule,
            event,
            updated_at,
            action: b.value,
            confirmed_missing: retry,
          });
          if (host.isConnected) await missionControl();
        } catch (error) {
          b.disabled = false;
          notify(error.message);
        }
      }),
  );
}

async function simulateWorkflow(id) {
  const item = state.workflows.find((w) => w.id === id);
  const report = await featureApi(
    "workflows/" + encodeURIComponent(id) + "/simulate",
  );
  const lines = report.plan.map(
    (n) => `<li>${escapeHtml(n.id)} · ${escapeHtml(n.reason)}</li>`,
  );
  showDetail(
    "Dry run",
    `<p>Plan and sample execution. No agents, tools or external writes are invoked.</p><p>${escapeHtml(item.lifecycle?.active === false ? "Blocked until activated" : report.valid ? "Definition valid · runtime authorization still applies" : report.errors.join(" "))}</p><ol>${lines.join("")}</ol><p>${escapeHtml(
      Object.entries(report.limits || {})
        .map(([k, v]) => k + " " + v)
        .join(" · "),
    )}</p><pre class="workbench-output">${escapeHtml(report.flow.join("\n"))}</pre>
    ${
      item.document?.graph || item.document?.steps
        ? `<form id="mission-simulator"><h3>Test a path</h3>
    <label>Sample workflow input (JSON)<textarea name="input" required>""</textarea></label>
    <label>Simulated outputs by step ID (JSON)<textarea name="outputs" required>{}</textarea></label>
    <p>Use true for a simulated approval. For a map iteration, use a key like each/0/count.</p>
    <button>Simulate path</button><div role="status" id="mission-sample"></div></form>`
        : ""
    }`,
  );
  const form = $("mission-simulator");
  if (form)
    form.onsubmit = async (event) => {
      event.preventDefault();
      const host = $("mission-sample"),
        button = form.querySelector("button");
      button.disabled = true;
      try {
        const data = Object.fromEntries(
          [...new FormData(form)].map(([k, v]) => [k, JSON.parse(v)]),
        );
        const result = await featureApi(
          "workflows/" + encodeURIComponent(id) + "/simulate",
          data,
        );
        host.innerHTML = `<h4>${escapeHtml(result.status)}</h4><ol>${result.steps.map((s) => `<li>${escapeHtml(s.id)} · ${escapeHtml(s.reason)}${s.preview ? `<pre class="workbench-output">${escapeHtml(s.preview)}</pre>` : ""}</li>`).join("")}</ol>${result.output ? `<h4>Result</h4><pre class="workbench-output">${escapeHtml(result.output)}</pre>` : ""}`;
      } catch (error) {
        host.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    };
}

function missionCommands() {
  const commands = [
    ["Mission Control", missionControl],
    ...[...document.querySelectorAll("a[data-view]")]
      .filter((a) => !a.hidden)
      .map((a) => [a.textContent.trim(), () => (location.hash = a.hash)]),
    ...state.workflows
      .filter((w) => !w.error)
      .flatMap((w) => [
        ["Dry run · " + w.id, () => simulateWorkflow(w.id)],
        ["Run workflow · " + w.id, () => openEditor("workflow-run", w.id)],
      ]),
    ...state.runs.map((r) => ["Inspect · " + r.id, () => showRun(r)]),
  ];
  showDetail(
    "Commands",
    '<input type="search" aria-label="Find command" id="mission-query" placeholder="Find a page, workflow or run"><div id="mission-results"></div>',
  );
  const field = $("mission-query");
  field.oninput = () => {
    const matches = commands
      .filter(([label]) =>
        label.toLowerCase().includes(field.value.toLowerCase()),
      )
      .slice(0, 40);
    $("mission-results").replaceChildren(
      ...matches.map(([label, action]) => {
        const b = document.createElement("button");
        b.className = "secondary";
        b.textContent = label;
        b.onclick = async () => {
          $("detail").close();
          try {
            await action();
          } catch (e) {
            notify(e.message);
          }
        };
        return b;
      }),
    );
  };
  field.onkeydown = (e) => {
    if (e.key === "Enter")
      $("mission-results").querySelector("button")?.click();
  };
  field.oninput();
  field.focus();
}
$("mission-open").onclick = missionControl;
$("mission-search").onclick = missionCommands;
document.addEventListener("keydown", (event) => {
  if (
    (event.ctrlKey || event.metaKey) &&
    event.key.toLowerCase() === "k" &&
    state.ready &&
    !document.querySelector("dialog[open]")
  ) {
    event.preventDefault();
    missionCommands();
  }
});
document.addEventListener("click", (event) => {
  const id = event.target.closest("[data-simulate]")?.dataset.simulate;
  if (id) simulateWorkflow(id).catch((error) => notify(error.message));
});
