# Ghabs on Studio MCP

This optional profile uses the team Studio Streamable HTTP endpoint `/api/mcp`.
It is disabled by default. It requires a dedicated Nexus identity named `ghabs`,
one project per Studio root and private state directory, and the Studio OpenAPI
validator (`jsonschema`). Reserve the `ghabs-` definition and schedule namespace
for this identity: only those can ever be changed or run through it. Never share a state directory across
projects or reuse the shared MCP secret, a member session or an owner API token.

**Only the read-only start below is ready to use. Changes and runs are not
ready:** their approval step does not protect anything on a server where the bots
share one account. Do not enable `write`, `execute` or `destroy`.

## Read-only start

What it needs:

1. A Nexus identity `ghabs` with access to one project, and the role `viewer` for
   it in this Studio's team configuration. Studio refuses the owner role.
2. A new token used for nothing else: `ghabs_` followed by 64 random hex
   characters. The client keeps the token. Studio gets only the SHA-256 hex digest
   of the whole token, without a newline.
3. Three variables in the environment of the Studio service:

   | Variable | Value |
   |---|---|
   | `NEXUS_STUDIO_GHABS_TOKEN_SHA256` | The digest |
   | `NEXUS_STUDIO_GHABS_PROJECT` | The project key of this Studio's team configuration |
   | `NEXUS_STUDIO_GHABS_SCOPES` | `read` |

4. The four reviewer variables (`..._OWNER_DIR`, `..._OWNER_UID`, `..._ATLAS_DIR`,
   `..._ATLAS_UID`) stay unset. Nothing can then be approved.

What Ghabs can see with the scope `read`:

- **Every agent and workflow of this project, with all saved versions.** That
  includes their instructions, prompts and settings. Studio has no private or
  restricted definitions: every member of the project can already see all of them.
- Its own runs and schedules. Runs, conversations, files and schedules of other
  people stay hidden. A definition shows only the IDs of the connections, skills
  and models it uses, not their content.
- Only the project named in `NEXUS_STUDIO_GHABS_PROJECT`. If the team
  configuration has another project, every request is refused.

Check the existing definitions first:

- Values that look like credentials are shown as `[redacted]`. Everything under
  `env` or `headers` is hidden too. A bare secret in an instruction, without a word
  such as "password" before it, can't be recognized. Look for these, also in older
  versions, and replace the secret itself if you find one.
- A definition file that can't be parsed, or that is a link to another file, is
  listed by its ID only.
- A definition file with an empty `steps:` or `spec:`, whatever its ID, makes
  `studio_status` fail. Fill in or remove that file.

Studio reads the variables and roles when it starts, so the owner restarts it
afterwards.

Then the owner connects one client:

- Use a dedicated Codex profile with its own Codex home. **Never give this
  connection to agents that Studio starts,** and keep the token out of their
  environment and prompts.
- Put the token in `GHABS_STUDIO_BEARER` through the secret manager of the
  client's computer. Never write it in a file of the repository or on a command line.
- Add the connection. This changes the client's settings. Replace the example
  address with the public HTTPS address of this Studio:

  ```sh
  codex mcp add ghabs-studio --url https://studio.example.test/api/mcp --bearer-token-env-var GHABS_STUDIO_BEARER
  ```

- Another client needs Streamable HTTP, the same address and the header
  `Authorization: Bearer <token>`. Send no cookies and no `X-Principal-Id`. Orca's
  own `orca mcp` command can only list connections.

For the first test, start a new session and list the tools. Exactly these five
must be offered: `studio_status`, `inspect`, `versions`, `validate` and `get_run`.
If any other tool appears, such as `start_run`, switch the connection off. Then
call `studio_status`.

To switch it off, remove the project access of `ghabs` in Nexus; every request
checks it. Then remove `NEXUS_STUDIO_GHABS_TOKEN_SHA256` and restart Studio, and
delete the token and the connection from the client.

## Run the local example

From a clean source checkout with test dependencies, jsonschema and the optional
MCP SDK installed, run

```sh
python -m pytest -o addopts= -q tests/test_studio_ghabs.py tests/test_studio_ghabs_reviews.py tests/test_studio_redaction.py
```

The example in `examples/nexus-bot/scripts/ghabs_mcp_demo.py` runs through
`test_bot_demo`. It creates an agent, passes its ID into both steps of a
workflow, validates it and submits it once. The harness binds a temporary
loopback server, substitutes a fake provider and simulates both reviewers
in disposable directories. Never use that automatic review fixture for real work.
The SDK test exercises initialization, discovery, status and session cleanup.
No bot, existing Studio instance or external provider is needed.

## Owner setup for changes and runs (not ready)

This describes the current code for reviewers. Do not follow it on a live Studio.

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
| `NEXUS_STUDIO_GHABS_OWNER_UID` | Numeric Unix UID of the owner reviewer |
| `NEXUS_STUDIO_GHABS_ATLAS_UID` | Numeric Unix UID of the Atlas reviewer |

3. Start with read access. Before enabling writes, an administrator must verify
   the mapping between the two human or service identities and their separate
   Unix accounts. Neither reviewer may control the other account, the Studio
   service, its environment or its mount namespace. Studio must run unprivileged,
   with no mount or ownership-changing capabilities. Only the respective
   reviewer may write on the source side. Keep the two sources inaccessible to
   the bot, Studio workers and other reviewers. If this separation cannot be
   established, stay read-only.

   The verifier requires Linux with procfs and two different ext4 or XFS
   filesystems, each presented once as a read-only mount of the filesystem
   root in the Studio namespace. Use absolute mount points without spaces,
   symlinks or writable ancestors. Ancestors must belong to root. Each mount
   root and its markers must belong to its own configured nonzero UID, distinct
   from Studio and the other reviewer. Use directories mode 0755 and empty
   regular files mode 0644. The check refuses a Studio process that is root,
   holds any Linux capability or has mixed user IDs, and a reviewer UID that is
   the overflow UID of a user namespace. No special bits, group or other writes, ACLs,
   hardlinked files, bind aliases or nested marker mounts are accepted.
   Mount paths must stay outside the workspace. Mirror these controls in
   scheduler workers. An unavailable check or missing approval blocks the
   action. The checks cannot establish who controls an external account or
   ensure that an administrator is trustworthy. Have Atlas verify the actual
   isolation and a harmless reviewed operation before authorizing real work.
   Deployment and process restarts remain owner actions.

4. Connect the client as described in the read-only start.

## Review and execution

A mutation first returns `executed: false`, a `pending_review` digest and
dependency revisions. Each reviewer must independently check the exact tool,
JSON arguments, project, current revisions, budget and side effects. Recompute
the digest with `nexus.core.studio_ghabs.review_key(project, name, args, revisions)`.
Only after approval, each reviewer creates an empty file named by that digest
on their own source filesystem. After both markers are visible through
Studio's read-only mounts, repeat the identical call. Review files authorize
matching requests until removed. Remove them after use, retaining schedule
enablement files only for the desired lifetime. Capturing a private failed
checkpoint also requires execute scope and both reviews. Studio audits attempted
mutations under `ghabs-audit` with action, digest, actor, project, time, outcome and applicable resource and job IDs.
A failed change stays in the audit as `failed`, also with SQL state, where the
other records are rolled back. Its definition file may still have changed, so
inspect it. Review proposals and failed access checks do not create audit records.

Use `inspect` and `versions` before `edit`, `activate` or `delete`. These require
the current revision. Activation restores the selected definition while Studio
retains separate build activation controls. Launch with a stable unique
`idempotency_key` for one intent. Poll `get_run`. Use `pause` before the next
YAML step, then `continue_run` only for an operator pause. A final step may finish
before the pause. The review response includes the running workflow ID,
current step, status, pause generation, task and assigned agent digests,
and a digest over the saved YAML state
and runtime, including frozen agent and workflow snapshots. If a step changes
during review, obtain fresh approvals. An accepted pause increments the
generation. Continuing needs a separate review for that generation and state.
The `context` field shows the redacted task and the frozen steps with their
agents and prompts, shortened. It does not include intermediate outputs.
Resolve human gates in Studio. For failed or interrupted YAML,
capture a `checkpoint`, review the digest and use `resume`. Each failed attempt
needs its own `resume` review, even when it fails at the same step. Review prior
effects before retrying. Use `cancel` to stop a private job.

Schedules start disabled. Use `set_schedule` with the current revision to enable
or pause. Each dispatch rechecks project access, execute scope, approvals and
target revisions. The review binds the normalized task, target, time,
timezone, cadence and inputs. Changed data blocks dispatch even at the same
catalog revision. Pause and re-enable with fresh reviews after changes.
Use `archive_schedule` to retire one. To revoke access, pause schedules, remove
review files, revoke project membership and rotate or remove the bearer digest.
Cancel active work explicitly.

## Upgrading from the earlier local prototype

Private job ownership now includes the project key. Old unbound jobs are
inaccessible to this profile. Inspect and retire them in the original Studio
workspace before switching. Never resubmit an uncertain launch to recover
visibility. Re-review pending actions and re-enable schedules with fresh
approvals. Existing approvals without the new state or content digest cannot
authorize those operations. Remove obsolete markers.

Ghabs refuses deletion while another workflow or active catalog reference
uses the definition. Repoint the reference or retire it first. A managed
ordered workflow with missing agent dependencies can still be inspected,
edited, restored to a valid version or deleted. Launch and continuation
require resolvable dependencies. Repair unsupported document shapes in Studio.
An unreadable workflow file in the workspace blocks every deletion, because its
references cannot be checked. Repair that file in Studio first.
The deletion check covers this connection only. A Studio member who deletes an
agent directly can still leave a workflow without it.

## Limits

Only ordered YAML steps with one local agent per step are supported. Each step
can reference the preceding output with `{result}`. No nested workflows, graph
branches, arbitrary tools, connectors, generic grants or self-approval are exposed.
Agent calls cannot be suspended mid-provider request. Agent retries need a new
reviewed launch. Definitions have Studio deletion and version history, without
a separate archive flag. Schedules support one-time and interval dispatch.
Run summaries include bounded, best-effort redacted text. Redaction covers the
values of `Authorization` and `Cookie` headers, bearer values, passwords in URLs
and common key, token, password and secret assignments. Other fields on the same
line stay readable. It cannot recognize a bare secret without such a marker. Do
not include
credentials in prompts, definitions or results. The latest 100 matching jobs
are listed. Other member and operator connections retain their existing policies.
