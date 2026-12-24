# Studio operations review

21 December 2026 · Local source · Unreleased

## Operator walkthrough

1. Open **Activity → Mission Control**. Refresh the snapshot to review the last 100 visible runs, including approvals, failures and interruptions. Inspect a run to see its execution replay and trace ID. The trace ID matches the run’s OpenTelemetry export. Only events exposed to Studio are available. HTTP MCP and A2A requests carry W3C trace context. Peers must support propagation for end-to-end correlation. Run diagnostics flag repeated steps, provider failures, missing action receipts, large inputs and slow steps.
2. Open **Schedules and connector configuration**. Local checks report disabled connectors, missing prerequisites and delegated OAuth issues. On supported enabled connectors an owner can choose **Check now** or **Check every 5 min**. Both use the saved read-only probe. The scheduler checks for due work every 30 seconds. A connector revision change or loss of execution rights stops the watch. Stop checks to remove its saved state.
3. Choose **Workflows → Dry run** before starting work. This static plan lists branches, nested bodies, approval requirements, rule bindings and local connector problems. It runs no tools or models. For native graphs and convertible sequential YAML workflows, enter sample input and a JSON object of simulated step outputs. The simulator evaluates conditions, switches, maps, loops and nested graphs against that data. Use true for a simulated approval. Example output keys include `approve` and `each/0/count`. Input and mock data are limited to 64 KiB, output accounting to 512 KiB and execution to 500 node visits or the lower operator limit. Imported interop templates and YAML with unsupported control fields retain static plans. Live exception handlers, provider responses and remote policies need separate verification. The plan does not authorize actions or predict external service responses. **Versions** compares saved fields with the current definition. Activation restores the reviewed file for new runs.
4. For a failed workflow, check the last event and review external effects. Prefer **Retry and continue** when offered. Studio uses the saved checkpoint and a digest-bound receipt. A repeated submission of the same retry returns its receipt. A new step re-run is a separate execution that can repeat actions and uses current agent instructions. Resolve uncertain integration effects in Workspace tools first. The debugger shows resolved Graph v2 root inputs, task or upstream previews, saved outputs up to 2,000 characters, recorded routes and elapsed time. These previews are not exact provider prompts. Parallel YAML and runs without saved checkpoints have limited recovery.
5. Press **Ctrl+K** or **Cmd+K** outside dialogs to find pages, workflow launches, simulations or runs. Launch commands open the normal input form.
6. Review [notification setup](STUDIO-NOTIFICATIONS.md) in standalone Studio. The operator owns the destination. The canvas lists usable rules. Hosted mode requires an explicit owner and service credential. Delivery review is limited to owner sessions. SQL workers share pending notifications through workspace state. Launch checks do not guarantee successful delivery. The worker polls changed runs every ten seconds and reconciles history on startup and every five minutes. Rule baselines and delivery claims persist. Wait for the worker’s initial poll after adding a rule or changing mode before starting a test run.
7. For an uncertain delivery, inspect the destination. Acknowledge a reviewed result or explicitly confirm the message is missing before retrying. Any manual retry can duplicate a delayed post. Changed rule bindings, connector revisions and stale review submissions block retry. An outstanding claim becomes reviewable after five minutes. The system never automatically resends it.

## Launch and recovery

For `POST /api/runs` or `POST /api/studio/runs/{id}/rerun-step`, send a fresh `idempotency_key` of 16 to 80 letters, digits, underscores or hyphens. Reuse it for a repeat submission with exactly the same inputs. Receipts are scoped to workspace, requester and API token. Reusing the key with a changed request is rejected. Keep receipts as long as duplicate submissions must be recognized. Browser workflow and tool launch forms generate keys where the browser supports UUID generation.

A workflow interrupted before its first checkpoint can restart from its retained request after review if the definition still matches and no node execution is recorded. Later retries use saved checkpoints. Studio does not assume that a missing remote receipt means an action failed. Check an external service before explicitly authorizing another attempt.

## Limits and estimates

Set these optional environment variables on the Studio server and workers before startup. Omit a setting to keep existing behavior.

| Variable | Effect |
| --- | --- |
| NEXUS_STUDIO_MAX_CALLS | Positive integer provider reservations per run, including failed attempts |
| NEXUS_STUDIO_MAX_SECONDS | Positive integer wall-clock window from execution start, including delays. An approval pause consumes the window and the remaining time is checked on resume |
| NEXUS_STUDIO_MAX_TOKENS | Positive integer reported tokens before refusing another invocation |
| NEXUS_STUDIO_MAX_USD | Positive estimated USD threshold, minimum 0.000001 |
| NEXUS_STUDIO_MAX_DELEGATES | Positive integer ceiling on specialist selections and dispatched delegations, including linked peer calls |
| NEXUS_STUDIO_MAX_PROBE_SECONDS | Provider readiness timeout when there are fallback candidates. Defaults to 10 seconds |
| NEXUS_STUDIO_MAX_FALLBACKS | Additional provider candidates allowed per dispatch. Zero keeps only the first |

Calls through Studio observability share persisted counters for a run. Cost and tokens are accounted after calls finish. A final call or concurrent calls may exceed a threshold. Missing usage or prices block subsequent calls under the affected limit. A timeout cannot guarantee cancellation of already dispatched external work. Calls and token budgets apply to Studio-metered provider invocations. Independent remote agent internals require limits at that service. Existing monthly spending limits and workflow bounds still apply. Configure the fallback order in Controls. Provider limits, partial streams and exact-provider evaluations retain existing retry restrictions.

Mission Control shows 30-day usage for the current account and current-month workspace estimates. Provider, agent and workflow views group the same calls. Older traces may lack workflow IDs. Subscription use has no per-token charge in these estimates. Unpriced calls are counted separately. Timing and error suggestions are heuristics. They do not automatically modify workflows.

## Local verification and outstanding acceptance

Run the disposable example from the repository root with the Studio dependencies installed.

```sh
PYTHONPATH=. python -m examples.nexus-bot.scripts.studio_mission
```

Local checks cover file-backed execution, SQLite, a disposable PostgreSQL 18 instance, mocked delivery failures, recovery, limits, usage and Chromium navigation. Before rollout, verify hosted account isolation and worker restart behavior with the target SQL store, check real provider tariffs and delegated credentials, and test delivery in an approved private destination. No hosted deployment, desktop packaging or publication is recorded by this review.

## Adaptive provider readiness

When an approved fallback exists, Studio uses the last 16 successful checks for the same account and provider in this worker. After five samples the wait is the largest of two seconds, four times the median and 1.5 times the slowest sample, capped by the operator ceiling. Failure, 15 minutes of inactivity or a restart restores the full wait. Evaluations, single-provider requests and the final candidate keep their existing behavior. This adjusts the readiness timeout only. It never races model calls or changes provider order. Run diagnostics show the adjustment and observed slowdowns.
