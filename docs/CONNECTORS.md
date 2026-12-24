# Connectors & Credentials in Nexus ARC

This document describes the emerging connector model for Nexus ARC: where
OAuth flows, token handling, provider adapters, and authenticated external
actions should live.

## Why this exists

AI agents are easy to connect to toy tools and hard to connect safely to real
systems.

The difficult part is usually not prompting. It is everything around the API:

- OAuth and app registration
- access token storage
- refresh token lifecycle
- scope boundaries
- provider-specific quirks
- auditability of external actions
- deciding which agent is allowed to use which credentialed capability

Nexus ARC is the right place to own that complexity.

## What a connector is

In Nexus ARC, a **connector** is the combination of:

1. **authentication model**
   - OAuth 2.0
   - API keys
   - service account credentials
   - sessionless token exchange when supported

2. **credential storage + lifecycle**
   - encrypted or protected storage
   - refresh / expiry tracking
   - revocation / invalidation handling

3. **provider adapter logic**
   - request/response normalization
   - pagination, retries, backoff
   - error translation
   - rate-limit awareness

4. **workflow-facing actions**
   - reusable operations that agents or workflows can invoke
   - examples: `github.issue.create`, `email.send`, `linkedin.profile.me`

5. **audit hooks**
   - what was called
   - by which workflow / operator / agent
   - with which outcome
   - without exposing raw secrets

## What belongs in Nexus ARC vs OpenClaw

### Belongs in Nexus ARC

- provider registration metadata
- OAuth start/callback/refresh flows
- token persistence
- connector configuration
- normalized provider models
- rate-limit state and retry policy
- bridge endpoints for authenticated actions
- workflow-safe external action execution
- auditing of connector usage

### Belongs in OpenClaw

- conversational UI
- operator commands and summaries
- agent interaction / planning
- approval prompts and human-facing explanations
- invoking Nexus ARC bridge commands

### Mental model

- **OpenClaw** asks for work to be done
- **Nexus ARC** knows how to do authenticated work safely

## Canonical connector lifecycle

### 1. Register app / auth config

Example inputs:

- client id
- client secret
- redirect URI
- scopes
- provider-specific metadata

### 2. Start auth flow

Nexus ARC should be able to expose a bridge action such as:

- `connector.auth.start(provider="linkedin")`

Result:

- authorization URL
- opaque state token
- callback tracking metadata

### 3. Complete callback

Nexus ARC receives the callback and stores:

- access token
- refresh token (if available)
- expiry
- scopes granted
- auth status

### 4. Expose normalized actions

Once connected, the connector exposes workflow-facing actions such as:

- `linkedin.profile.me`
- `linkedin.auth.status`
- `linkedin.company.lookup`
- `github.issue.create`
- `email.send`

The action shape should be stable even if provider-specific API details change.

### 5. Track auth/runtime state

Nexus ARC should record:

- token validity
- last refresh attempt
- recent auth failures
- rate-limit state
- connector health

### 6. Audit usage

For each action, Nexus ARC should be able to answer:

- which workflow called it
- which operator or bridge client triggered it
- whether it succeeded or failed
- what provider resource was touched

## Connector design principles

### 1. Normalize late, not too early

Do not flatten provider-specific semantics so aggressively that useful detail is
lost.

Bad:
- one giant generic `social_api.call`

Better:
- explicit provider actions with normalized outputs where it helps

### 2. Hide secrets, not metadata

Secrets should never be returned to operators or agents.

But these should be visible:

- auth status
- scopes granted
- token expiry window
- connector health
- last successful use

### 3. Connector actions should be workflow-safe

An action should be designed to work inside a workflow with:

- retries
- timeouts
- idempotency assumptions
- audit trails
- approval gates where needed

### 4. Bridge-first, not runtime-hack-first

If OpenClaw or another operator surface needs a connector capability, prefer
calling a Nexus ARC bridge/operator endpoint over duplicating OAuth/API logic in
that runtime.

### 5. Policy matters

Credentialed actions should eventually support policy decisions such as:

- which workflows may use this connector
- which agents may invoke which actions
- whether human approval is required
- whether write actions are allowed at all

## Suggested connector structure

A likely long-term shape inside Nexus ARC could be something like:

```text
nexus/
  adapters/
    integrations/
      linkedin/
        client.py
        oauth.py
        models.py
        actions.py
        storage.py
        health.py
      github/
      google/
      email/
```

Possible separation of concerns:

- `oauth.py` → auth flow and token refresh
- `client.py` → low-level API client
- `models.py` → normalized objects
- `actions.py` → workflow-facing operations
- `storage.py` → token/config persistence
- `health.py` → runtime status and rate-limit tracking

## Example: LinkedIn

Current implementation note: Nexus ARC now includes a reusable LinkedIn connector foundation that powers OAuth callback profile resolution, stored auth status inspection, `linkedin.profile.me`, and the existing publish adapter from the same credential-aware client layer.


If Nexus ARC adds an official LinkedIn connector, the connector should probably
focus on what the official API can support safely and durably:

- auth status
- current identity/profile info
- company/profile metadata where available
- normalized lead/contact enrichment

OpenClaw/Jarvis can then do things like:

- ask Nexus whether LinkedIn is connected
- enrich CRM contacts with LinkedIn metadata
- trigger workflow actions that depend on LinkedIn auth

But the connector itself belongs in Nexus ARC.

## Minimal bridge surface to target

A practical bridge/operator surface for connectors would include:

### Auth / status
- `connector.auth.start`
- `connector.auth.complete`
- `connector.auth.status`
- `connector.auth.revoke`

### Health / metadata
- `connector.health`
- `connector.scopes`
- `connector.last-used`

### Actions
- `connector.action.invoke`

Or, better, explicit namespaced actions such as:

- `linkedin.profile.me`
- `linkedin.company.lookup`
- `email.send`
- `github.issue.create`

## Recommended rollout order

1. **document the connector model**
2. **add credential/auth state primitives**
3. **add one official connector end to end**
4. **expose bridge/operator APIs for that connector**
5. **let OpenClaw operate it as a trusted surface**

## Short version

Nexus ARC should become the place where:

- external systems are connected
- credentials are stored safely
- provider APIs are normalized
- workflows use those integrations
- agent-triggered external actions are audited

That makes Nexus ARC more than an orchestration framework.
It becomes the authenticated integration backbone for agent systems.

## Run-as authority

`nexus/connectors/run_as.py` adds acting-user authority to connector calls.

- `RunAsContext(principal_id, acting_for, actor_kind, scopes, workflow_id, trace_id)`
  says who asks and whose credentials are used.
- Required scope is `<connector>.<action>`, for example `linkedin.connection.use`.
  Context scopes are `fnmatch` patterns (`linkedin.*`, `*`).
- If `principal_id != acting_for`, an active `DelegationGrant` from
  `acting_for` to `principal_id` must also cover the scope.
- Every decision emits a secret-free audit record (`event: connector.run_as`)
  to the `nexus.connectors.run_as` logger and any registered sinks.

```python
from nexus.connectors.linkedin import linkedin_connector_service
from nexus.connectors.run_as import RunAsContext

ctx = RunAsContext.self_service("nexus-user-1", ["linkedin.*"], workflow_id="wf-42")
conn = linkedin_connector_service.get_connection(nexus_id="nexus-user-1", run_as=ctx)
```

`run_as` is optional on the service; calls without it keep legacy behaviour.
Both LinkedIn credential paths now pass it: `publish_linkedin_text` and
`StudioCampaigns.linkedin_adapter`.

Rollout mode: `NEXUS_RUN_AS_MODE=audit` (default) logs denials and lets the
call proceed; `NEXUS_RUN_AS_MODE=enforce` blocks them. Run in `audit`, watch
for `connector.run_as denied` warnings, then switch to `enforce`.

The bridge endpoint `POST /api/v1/social/linkedin/publish` treats the
authenticated sender (`X-Sender-Id` + `X-Sender-Platform`, resolved through
the chat auth session) as the principal when the body names an explicit
`nexus_id`. Publishing for someone else then needs a delegation grant.

## Trace propagation

`nexus/core/trace_context.py` implements W3C `traceparent` without the OTel
SDK. The LinkedIn publish endpoint continues an incoming `traceparent` (or
starts a new trace), returns `trace_id` in the JSON response, stamps it on
run-as audit records, and forwards `traceparent` on LinkedIn API calls.
Grants are persisted in `SqliteGrantStore` (`nexus/connectors/run_as_grants.py`),
located at `NEXUS_RUN_AS_GRANTS_DB` or `<NEXUS_STATE_DIR>/run_as_grants.sqlite`
by default. If the path is not writable, the store falls back to in-memory
grants (failing closed towards denial) and logs a warning.

Manage grants over the authenticated command bridge:

- `GET /api/v1/operator/run-as/grants` (optional `grantor`, `grantee`, `include_expired`)
- `POST /api/v1/operator/run-as/grants` (`grantor`, `grantee`, `scopes`, optional `expires_at` or `ttl_seconds`, `grant_id`)
- `DELETE /api/v1/operator/run-as/grants/<grant_id>`

`WorkflowEngine` propagates W3C trace context across `create_workflow`,
`start_workflow`, `complete_step`, transition/completion callbacks, and
audit events (`trace_id` and `span_id`), persisting `traceparent` and
`trace_id` in `workflow.metadata`.

## Unified MCP endpoint

Studio exposes a unified Streamable HTTP MCP server at `POST /api/mcp`
(tailnet URL: `https://arc.ghabs.me/api/mcp`) alongside the per-entrypoint
endpoints at `POST /api/mcp/<entrypoint_id>`.

- Auth: set `NEXUS_STUDIO_MCP_TOKEN` and send `Authorization: Bearer <token>`,
  or send a personal `nxs_` API token, or use a signed-in Studio session. A
  browser session must also send its `X-Nexus-Studio-Token` header.
- Permissions: in team mode a member has the same role and privacy limits here
  as in Studio. Each tool has a minimum role (`UNIFIED_TOOL_ROLES` in
  `nexus/core/studio_mcp_server.py`; a tool without one is refused), and
  members see only their own records unless they are owners. A member can grant
  or revoke run-as access only for their own account.
- Optional headers:
  - `traceparent`: W3C trace context continued across tool calls and recorded
    on Studio runs and run-as audit records.
  - `X-Principal-Id`: the principal used for run-as checks. Only a caller with
    `NEXUS_STUDIO_MCP_TOKEN` can set it; for members it is their own account.
- Protocol: Streamable HTTP with `POST /api/mcp` (`initialize`, `ping`,
  `notifications/*`, `tools/*`, `resources/*`, `prompts/*`), `GET /api/mcp`
  (SSE with `Accept: text/event-stream`), and `DELETE /api/mcp` (session close
  via `Mcp-Session-Id`). Stateless `POST` calls without `Mcp-Session-Id` also
  work.
- Tools cover Studio status, catalog read/authoring (`save_agent`,
  `save_workflow`, `save_catalog_item`, `archive_catalog_item`), runs
  (`list_runs`, `get_run`, `start_run`, `cancel_run`), Quick Build
  drafts (`create_quick_build`; review and activation stay in Studio; `/api/quick-build/mcp`
  offers only this, see [STUDIO.md](STUDIO.md)), entrypoint A2A tasks,
  evaluation reports, Agent Link connected agents, run-as grants
  (`list_run_as_grants`, `create_run_as_grant`, `revoke_run_as_grant`),
  LinkedIn connector actions (`linkedin_auth_status`, `linkedin_publish`),
  per-agent memory (`agent_memory_*`), sandboxed volumes (`*_volume`,
  `volume_*`), cross-worker cancellation status (`get_cancel_status`), and
  runtime guardrails (`guardrails_status`).
- `NEXUS_STUDIO_MCP_TOKEN` is not tied to an account. In shared Studio it can read status and
  the catalog, but starting runs or Quick Build drafts needs an API token with the operator
  role: an owner creates one in **Workspace tools → Controls → API tokens**.

Runtime guardrail environment variables:

- `NEXUS_TOOL_MAX_WALL_SECONDS` (default `30`)
- `NEXUS_DISK_MIN_FREE_MB` (default `100`)
- `NEXUS_VOLUME_MAX_WRITE_MB` (default `16`)

```json
{
  "mcpServers": {
    "nexus-arc": {
      "url": "https://arc.ghabs.me/api/mcp",
      "headers": {
        "Authorization": "Bearer ${NEXUS_STUDIO_MCP_TOKEN}"
      }
    }
  }
}
```

### Google Cloud observability

The optional [GCP observability connector](GCP-OBSERVABILITY.md) exposes scoped
read-only GKE and Cloud Run health checks through an operator-installed stdio
MCP server.

For operator-configured workflow results and GCP alerts, see [Studio Notify](STUDIO-NOTIFICATIONS.md).
