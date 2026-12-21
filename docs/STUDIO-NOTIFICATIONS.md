# Studio Notify and GCP alerts

No rules run by default. Standalone Studio uses operator-managed rules. Hosted
Studio additionally requires `NEXUS_STUDIO_NOTIFICATION_OWNER` set to the Nexus ID
of a project owner on the server and workers. Configure the connector with
`credential_scope` set to `service` and supply the service credential on the worker.
Owners can inspect and reconcile deliveries from Mission Control in an interactive
session. Other accounts see rule readiness only. A removed owner, disabled
connector or changed revision blocks delivery. This is separate
from channel replies and ordinary Integration actions, which still require approval
for external writes.

1. In Studio **Connectors**, save and enable a Telegram bot, Discord bot, or Slack
   connector with **Send** enabled. Pick one private destination. Copy its saved
   connector ID, current revision and exact channel ID. For Slack use the channel
   ID, not its name; for Discord use the bot, not a webhook.
2. Copy [the preview rules example](../examples/nexus-bot/config/studio-notifications.example.json)
   to a file outside agent workspaces, writable only by the operator. Replace the connector
   fields, workflow ID and target with your own values. For GCP, install
   `nexus-arc[gcp-observability]` and configure the Studio server's read-only ADC
   and `NEXUS_GCP_TARGETS_FILE` as in [GCP observability](GCP-OBSERVABILITY.md).
3. Set `NEXUS_STUDIO_NOTIFICATION_RULES_FILE` to the absolute path and start Studio.
   Leave both rules in `preview`. Wait for the binding in **Activity → Mission Control**. Run your workflow and check the notification center
   and `notification-deliveries` state records. Preview does not contact chat platforms.
4. To opt in to posting after reviewing the destination and generated messages,
   change one rule to `live`, start a **new** dev run, and verify one message lands
   in that channel. Connector edits require updating the pinned revision in the
   rule. Switching modes starts fresh, without replaying preview events.

## Workflow results

For Graph v2, **+ Notify** lists active operator rules for this workflow. Select a rule such as `workflow-result`. A missing or inactive binding blocks launch.
It records the request at that point and posts only once the run ends. With
`trigger: "step"`, successful runs post only if they reached that Notify step;
failed, cancelled and interrupted runs still post if they never got there. With
`trigger: "terminal"` no step is needed. Rules apply only to the explicitly
configured workflow and to runs started after the rule first becomes active.
A rejected launch that never creates a run cannot generate a completion result.

Posts contain the workflow ID, its final status and the Studio run ID, not raw
agent output, errors, prompts or artifacts. To send arbitrary content, use the
existing Integration action with its regular approval gate.

## GCP alerts

A rule watches one metric on one named GKE or Cloud Run target. The threshold is
inclusive and uses the metric's native unit (e.g. a CPU ratio of `0.8` is 80%).
Studio checks one five-minute bucket with a five-minute ingestion delay. Two
consecutive fresh breaches open an alert. The first fresh healthy sample closes
it. A missing, partial, unavailable or stale sample is unknown: it breaks the
opening streak but never recovers an open alert. Skipped buckets aren't backfilled.
Example metric names: `cpu_request_ratio` and `memory_request_ratio` on GKE;
`cpu_utilization_p95` and `request_latency_p95` on Cloud Run. Use the
`metrics` keys from your target's `gcp_check_workload` response for other signals.

Rule state and delivery claims persist across restarts. A claimed post is not
replayed if Studio stops during a send or the connector outcome is uncertain.
Check the destination before retrying manually. Remove the rule or switch back
to preview to stop unattended delivery.
