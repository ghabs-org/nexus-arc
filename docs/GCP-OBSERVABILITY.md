# GCP Observability connector

An opt-in local MCP server for diagnosing GKE and Cloud Run from **read-only
Cloud Monitoring** data. It has no GCP operation that changes infrastructure,
does not read workload logs or secrets, and does not connect to a Kubernetes
control plane. It isn't installed or exposed on the shared Studio HTTP MCP
gateway automatically.

## Setup

1. Install the optional extra in the runtime running the MCP process:
   `pip install -e '.[gcp-observability]'`.
2. Give the MCP process a dedicated Google workload identity that has
   Monitoring Viewer (`roles/monitoring.viewer`) only on approved projects.
   Use an attached service account on a Google VM or federation on an external
   runner. Avoid a downloaded service-account key. The connector uses
   Application Default Credentials with the Monitoring read-only OAuth scope.
3. Copy the
   [sample target configuration](../examples/nexus-bot/config/gcp-observability.example.json)
   to a path writable only by the operator. Replace the placeholders with a
   development project and specific workloads. Keep the environment and this
   file outside the agent's writable workspace. Do not mount the credentials
   into unrelated tools. A project-level IAM grant also permits other Monitoring
   reads from that identity; the target map narrows these two tools, not IAM.
4. Register this stdio MCP server with the agent provider selected by your
   Nexus bot (rather than the public Studio gateway). Substitute the real Python
   and config paths and set any required federation ADC environment on the
   process. Example in a client that accepts `mcpServers` JSON:

   ```json
   {
     "mcpServers": {
       "gcp-observability": {
         "command": "/opt/nexus/venv/bin/python",
         "args": ["-m", "nexus.connectors.gcp_mcp"],
         "env": {
           "NEXUS_GCP_TARGETS_FILE": "/etc/nexus/gcp-observability.json"
         }
       }
     }
   }
   ```

## What the tools report

- `gcp_check_workload(target, minutes=60)`: one recent window.
- `gcp_compare_windows(target, minutes=60)`: recent and preceding windows,
  both the same length. Valid windows are 15–360 minutes in steps of five.
  They exclude the newest ~5–10 minutes for Monitoring ingestion delay.

GKE scopes by project, cluster location and name, namespace and configured
pod-name prefix; optionally add an exact container name. Pick a prefix that
cannot also match another deployment. It reports CPU/memory utilization against
requests and limits, and restart deltas. Usage above request is not alone
evidence of throttling. Cloud Run scopes by project, region and service; it
reports CPU/memory, request/startup latency, requests, 5xx and instance counts
where available. A latency figure is the highest per-series p95 in a bucket,
not a pooled service p95. Instance count sums per-series bucket maxima, so
those peaks need not have occurred simultaneously.

For a queue consumer you can add an operator-configured gauge from Cloud
Monitoring with an exact queue label. Example target fragment:

```json
"queue": {
  "metric_type": "custom.googleapis.com/queue/backlog",
  "resource_type": "generic_task",
  "metric_labels": {"queue": "service-status-dev"}
}
```

This does not create/export a metric. The resource must support a project label,
and the gauge must already exist and be scoped to the intended queue. For
multiple matching series the connector uses the highest observed value in each
bucket, not their sum. Compare backlog change with resource saturation and
restarts. Confirm replica count, scheduling, throttling and downstream latency
separately before suggesting a change.

Each metric reports `ok`, `no_data`, `partial`, or `unavailable`. Empty series
are not treated as zeros, including a missing 5xx series. Truncated results
cannot produce totals. Per-window data links back to Metrics Explorer.

## Acceptance

In a development project, try: “Check the `queue-consumer-dev` backlog over the
last hour and compare it with the previous hour. Is there evidence for more
replicas, or do we need to look at downstream dependencies?” Confirm scope
and sampled points in Metrics Explorer before relying on recommendations.
Do the same for one Cloud Run service, checking units and latency against its
dashboard. Don't enable this adapter in a shared or production runtime until the
identity, target scoping, and metrics have been reviewed.

For an operator-owned Python workflow host, Nexus can consume the same server
through its existing MCP bridge. Use a private registry, not a shared
multi-tenant registry:

```python
import sys
from nexus.tools.mcp import call_server_tool

snapshot = await call_server_tool(
    sys.executable,
    "gcp_check_workload",
    {"target": "queue-consumer-dev", "minutes": 60},
    args=["-m", "nexus.connectors.gcp_mcp"],
    env={"NEXUS_GCP_TARGETS_FILE": "/etc/nexus/gcp-observability.json"},
)
```
