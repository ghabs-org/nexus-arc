# Ghabs on Studio MCP

This optional profile uses the team Studio Streamable HTTP endpoint `/api/mcp`.
It is disabled by default. It requires a dedicated Nexus identity named `ghabs`,
one project per Studio root and private state directory, and the Studio OpenAPI
validator (`jsonschema`). Reserve the `ghabs-` definition and schedule namespace
for this identity. Existing objects and version history with that prefix are in
scope. Check them before enabling access. Never share a state directory across
projects or reuse the shared MCP secret, a member session or an owner API token.

## Run the local example

From a clean source checkout with test dependencies, jsonschema and the optional
MCP SDK installed, run

```sh
python -m pytest -o addopts= -q tests/test_studio_ghabs.py
```

The example in `examples/nexus-bot/scripts/ghabs_mcp_demo.py` runs through
`test_bot_demo`. It creates an agent, passes its ID into both steps of a
workflow, validates it and submits it once. The harness binds a temporary
loopback server, substitutes a fake provider and simulates both reviewers
in disposable directories. Never use that automatic review fixture for real work.
The SDK test exercises initialization, discovery, status and session cleanup.
No bot, existing Studio instance or external provider is needed.

## Owner setup after Atlas review

1. Bind `ghabs` in the team's Nexus ACL and Studio role map. Use viewer for
   discovery, operator for jobs and schedules, builder for authoring and deletion.
   The owner role is refused. Configure the execution identity separately with
   appropriate limits. Keep the MCP credential out of Studio workers and prompts.
2. Generate a unique bearer consisting of `ghabs_` followed by 32 random bytes
   encoded as 64 hex characters. Deliver it privately to the dedicated Orca
   client. Give Studio only its SHA-256 hex digest over the full ASCII bearer,
   without a newline. Set the following in the dedicated Studio service environment
   and its schedule workers. Do not put these in the repository.

| Variable | Value |
|---|---|
| `NEXUS_STUDIO_GHABS_TOKEN_SHA256` | Bearer digest |
| `NEXUS_STUDIO_GHABS_PROJECT` | Exact team project key |
| `NEXUS_STUDIO_GHABS_SCOPES` | Space-separated subset of `read write execute destroy`, default `read` |
| `NEXUS_STUDIO_GHABS_OWNER_DIR` | Absolute directory controlled by the owner |
| `NEXUS_STUDIO_GHABS_ATLAS_DIR` | Separate absolute directory controlled by Atlas |

3. Keep the two review directories outside Studio roots, workers and shared
   mounts. Give Studio read-only access. Only the corresponding reviewer should
   have write access. The filesystem permissions establish reviewer identity.
   The MCP client cannot approve requests. Install the reviewed source and
   restart through the normal owner-controlled process. Begin with read access.
4. In a dedicated Orca Codex profile on the chosen host, supply the bearer as
   `GHABS_STUDIO_BEARER` through the host's secret manager. For a host using
   Codex MCP configuration, the following command **writes client settings**.
   Run it only during authorized activation with an isolated Codex home. Replace
   the sample origin with the team's exact public HTTPS origin.

```sh
codex mcp add ghabs-studio --url https://studio.example.test/api/mcp --bearer-token-env-var GHABS_STUDIO_BEARER
```

   Orca's installed `orca mcp` command offers listing only. For an Orca-managed
   connection use Streamable HTTP, the same URL and an Authorization header
   populated as `Bearer <dedicated token>` by a secure credential binding.
   Do not send cookies or a principal override. Start a fresh Ghabs session,
   inspect `tools/list` and call `studio_status`. Stop if generic tools such as
   `start_run` appear. Do not enable this connection in spawned Studio agents.
   Host registration and secret propagation need an owner-side smoke test.

## Review and execution

A mutation first returns `executed: false`, a `pending_review` digest and
dependency revisions. Each reviewer must independently check the exact tool,
JSON arguments, project, current revisions, budget and side effects. Recompute
the digest with `nexus.core.studio_ghabs.review_key(project, name, args, revisions)`.
Only after approval, each reviewer creates an empty file named by that digest
in their own directory. Repeat the identical call. Review files authorize
matching requests until removed. Remove them after use, retaining schedule
enablement files only for the desired lifetime. Capturing a private failed
checkpoint requires execute scope and no external action. Studio audits attempted
mutations under `ghabs-audit` with action, digest, actor, time and outcome.
Review proposals and failed access checks do not create audit records.

Use `inspect` and `versions` before `edit`, `activate` or `delete`. These require
the current revision. Activation restores the selected definition while Studio
retains separate build activation controls. Launch with a stable unique
`idempotency_key` for one intent. Poll `get_run`. Use `pause` before the next
YAML step, then `continue_run` only for an operator pause. A final step may finish
before the pause. Resolve human gates in Studio. For failed or interrupted YAML,
capture a `checkpoint`, review the digest and use `resume`. Review prior effects
before retrying. Use `cancel` to stop a private job.

Schedules start disabled. Use `set_schedule` with the current revision to enable
or pause. Each dispatch rechecks project access, execute scope, approvals and
target revisions. Pause and re-enable with fresh reviews after changes.
Use `archive_schedule` to retire one. To revoke access, pause schedules, remove
review files, revoke project membership and rotate or remove the bearer digest.
Cancel active work explicitly.

## Limits

Only ordered YAML steps with one local agent per step are supported. Each step
can reference the preceding output with `{result}`. No nested workflows, graph
branches, arbitrary tools, connectors, generic grants or self-approval are exposed.
Agent calls cannot be suspended mid-provider request. Agent retries need a new
reviewed launch. Definitions have Studio deletion and version history, without
a separate archive flag. Schedules support one-time and interval dispatch.
Run summaries include bounded, best-effort redacted text. Do not include
credentials in prompts, definitions or results. The latest 100 matching jobs
are listed. Other member and operator connections retain their existing policies.
