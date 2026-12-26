# Ghabs on Studio MCP

This optional profile uses the team Studio Streamable HTTP endpoint `/api/mcp`.
It is disabled by default. It requires a dedicated Nexus identity named `ghabs`,
one project per Studio root and private state directory, and the Studio OpenAPI
validator (`jsonschema`). By default only `ghabs-` definitions can be changed or run.
Project access below expands this only for the selected project. Never share a state directory across
projects or reuse the shared MCP secret, a member session or an owner API token.

**Start with read-only access.** Changes and runs exist too: Ghabs asks, and the
owner decides in Studio. **They must stay off until the bots run under their own
Linux account, without sudo, without docker rights and without access to Studio's
data.** Until then a bot on the same server could get around the approval.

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

4. `NEXUS_STUDIO_GHABS_CHANGES` stays unset. Without it nothing can be changed or
   run, whatever the scopes and the role are.

What Ghabs can see with the scope `read`:

- **Every agent and workflow of this project, with all saved versions.** That
  includes their instructions, prompts and settings. Studio has no private or
  restricted definitions: every member of the project can already see all of them.
- Its own runs and requests. Runs, conversations, files and schedules of other
  people stay hidden. A definition shows only the IDs of the connections, skills
  and models it uses, not their content.
- Only the project named in `NEXUS_STUDIO_GHABS_PROJECT`. If the team
  configuration has another project, every request is refused.

Check the existing definitions first:

- **Look for secrets in all definitions and their older versions.** Values after a word
  such as "password", and everything under `env` or `headers`, are shown as
  `[redacted]`. So are the usual tokens of GitHub, GitLab, Slack, AWS, Google and
  Telegram, JWTs and private keys. Any other bare secret can't be recognized. If you
  find one, replace the secret itself, because older versions keep it.
- A definition file that can't be read, for example with an empty `steps:` or `spec:`,
  or that is a link to another file, is listed by its ID as `unreadable`. The other
  definitions still work.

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
call `studio_status` with the expected `project` key.

To switch it off, remove the project access of `ghabs` in Nexus; every request
checks it. Then remove `NEXUS_STUDIO_GHABS_TOKEN_SHA256` and restart Studio, and
delete the token and the connection from the client.

## Selecting projects

Use one named MCP connection per authorized Studio project. Each connection has its
own HTTPS endpoint, token and digest, team configuration, root and private state.
Never repoint an existing root or private state directory at a different project.
Repeat the membership, isolation and current and historical definition checks above
for **each** project before granting access. There is no global credential or project
enumeration. Grant and revoke each project independently. Verify a different
project key is refused on each connection. Check that the bot account cannot
read the Studio private state, other project roots, or the owner’s session.
Do not place the MCP connection in any runtime agent profile.

Set `NEXUS_STUDIO_GHABS_PROJECT_ACCESS=on` on each participating Studio. This works
with read-only scopes first. Every tool now requires a `project` argument equal to
that server's configured team project key. For example, on a connection named
`studio-fiction`, call `studio_status` with `{"project":"fiction"}`. Verify
`project` equals `fiction` and `project_access` is true before proceeding. Choose
another named connection to switch projects. A wrong or missing target is refused.
With the flag unset the original namespace restriction remains and the project
argument is optional. A supplied mismatch is always refused.

## Changes and runs

Do not switch this on before the bots have their own Linux account, as described at
the top.

| Variable | Value |
|---|---|
| `NEXUS_STUDIO_GHABS_GAB_NEXUS_ID` | Gab’s verified Nexus ID, bound as owner of this project. Missing means read-only. |
| `NEXUS_STUDIO_GHABS_CHANGES` | `on`. Any other value, or none, keeps changes and runs off |
| `NEXUS_STUDIO_GHABS_SCOPES` | `read`, plus `write` (create, edit, restore), `destroy` (delete) and `execute` (runs) as needed |

The role of `ghabs` limits it further: `operator` can only run, `builder` can also
change and delete. Restart Studio afterwards.

How it works:

1. Ghabs asks for a change or run. Studio saves a request with the full content, the
   current revisions and the project, and does nothing else. The answer has a
   `request_id` and the status `pending`.
2. The owner opens **Approval inbox** in Studio and reviews the request. All of the
   content is shown, for edits before and after. For a run, that is the task and the
   agents and workflow it uses.
3. If the owner approves, Studio checks everything again and carries the request out
   once, right away. Ghabs sees the result in `studio_status`, with the `run_id` of a
   run or the `revision` of a change.

Rules:

- Only Gab, signed in through Nexus with the configured ID and owner role, sees
  and decides these requests. Other owners cannot decide them. API tokens, the MCP connections and `ghabs` itself are
  refused. The rules for all other items in the inbox stay as they were.
- A request expires after one hour. Studio records that the next time someone opens
  the inbox or Ghabs asks for something.
- Up to five requests can be open. A request can hold up to 128 KB.
- If anything it depends on changes, or access is switched off, nothing happens and
  Ghabs has to ask again.
- If a part looks like a credential, it is hidden, and the request can only be
  rejected. The same goes for characters that can't be seen.
- A task or workflow step can't refer to a saved prompt (`/name`) or agent (`@name`),
  because Studio would only fill in their text at the start. Ghabs is told to write
  the text out. Paths and addresses are fine.
- If Studio stops halfway, or can't tell whether something happened, the request
  becomes `uncertain`. It is never repeated. Check the result in Studio and then
  close it in the inbox.
- Each `pause`, `cancel`, `continue_run` and `resume` (retry) needs its own approval.
  Poll the request before assuming a run has stopped. A changed run invalidates the
  pending control. Only runs started through this project connection are eligible.
  Pause takes effect before the next ordered step. Pause and continue require an
  ordered workflow. Graphs support cancellation and, with project access, retry
  of failed or interrupted version 1 runs and interrupted version 2 runs without
  a saved outcome. Studio replays a saved version 2 failure, so those retries are
  refused. A graph retry requires matching local agents and graph, and binds the
  full checkpoint and run to the review. Review the completed outputs and node
  states before approving. A retry never decides a pending approval gate.
- Schedules are not available. One that Ghabs created with an earlier version, with a
  `ghabs-` ID, does not start while the connection is set up.
- An agent that a workflow, schedule or another resource uses can't be deleted.

Studio keeps every request in `ghabs-requests`. Each request, decision, expiry and
result, and each cancel and pause, is an entry in `ghabs-audit`.

To switch changes and runs off, remove `NEXUS_STUDIO_GHABS_CHANGES` and restart
Studio. Open requests can then only be rejected. Cancel runs that are still active
in Studio.

## Run the local example

From a source checkout with the test dependencies, jsonschema and the optional MCP
SDK installed, run

```sh
python -m pytest -o addopts= -q tests/test_studio_ghabs.py tests/test_studio_ghabs_requests.py tests/test_studio_redaction.py
```

The example in `examples/nexus-bot/scripts/ghabs_mcp_demo.py` runs through
`test_bot_demo`. It creates an agent, uses it in both steps of a workflow, validates
the workflow and runs it once. The test starts a temporary Studio with a simulated
provider and approves each request in the inbox as a test owner. No bot, existing
Studio or external provider is needed.

## Upgrading from an earlier local version

- The reviewer files and the variables `NEXUS_STUDIO_GHABS_OWNER_DIR`, `..._OWNER_UID`,
  `..._ATLAS_DIR` and `..._ATLAS_UID` are no longer used. Remove them.
- The tools `checkpoint`, `schedule`, `set_schedule` and `archive_schedule` are gone.
  `resume` takes the checkpoint itself.
- Runs belong to one project. Ghabs can't see older runs without a project.

## Limits

- Project access covers existing IDs, instruction agents, ordered steps and Studio
  graphs (including version 2) with local agents, delays and human gates.
  Ordered steps can include `name`, `description` and either `prompt` or
  `prompt_template`. Delay limits follow Studio validation (60 seconds in version 1,
  300 in version 2). For a graph,
  supply `graph` instead of `steps` to `create` or `edit`. Use `versions` and
  `activate` to restore. Edits replace the definition, so review the full diff.
  External agents, tool nodes, automatic retries, nested workflows and agents with
  attached tools or skills remain outside this reviewed subset. Inspect them in
  read-only mode. Project access refuses changes to scheduled or entrypoint targets
  and their workflow dependencies, including disabled schedules.
- Ghabs can't create a definition whose ID is taken. An unreadable workflow file
  blocks every deletion, because its references can't be checked.
- A step that needs a person's approval waits in Studio. Ghabs can't approve it.
- An agent that is answering can't be paused in the middle.
- Text of runs is shortened and redacted. Redaction covers `Authorization` and
  `Cookie` headers, bearer values, passwords in URLs and common key, token, password
  and secret fields. It can't recognize a bare secret without such a marker. Don't put
  credentials in instructions, tasks or results.
- `studio_status` lists the latest 100 runs and 20 requests.
- Requests are never deleted, also when they are closed. Each can take up to about
  128 KB, so the stored data grows over time.
