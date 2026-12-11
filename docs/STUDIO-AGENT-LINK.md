# Linked agents (agent link)

A linked agent needs no public endpoint. It opens one WebSocket **to** Studio,
describes itself and takes tasks over that connection. This suits agents on a
laptop, behind NAT or inside a notebook. A2A external agents work the other way
round: Studio calls their HTTP service (see
[rich external-agent tasks](STUDIO-M6-A2A-CLIENT.md)).

A linked agent is an external agent with **Connection → Agent link**, so it runs
wherever external agents run: **External agents → Run task**, the run API with
`kind: "external"`, launch lifecycle, ownership and team visibility. It can also
be an agent node in a version-2 workflow (see Workflow nodes).

## Setup

1. Put a long random link token in an environment variable on the Studio host,
   for example `CLAIMS_LINK_TOKEN`.
2. Under **External agents**, create an agent with **Connection → Agent link**,
   the **Linked agent name** the agent will present (letters, digits, `.`, `_`,
   `-`) and the token's environment variable. Enable it. Optionally list
   workspace agents it may call under **Agents it may call** (see Peer calls).
3. Start the agent pointed at `wss://<studio-host>/api/link/v1/connect` (or
   `ws://127.0.0.1:<port>/...` for a local desktop Studio) with:
   - `Authorization: Bearer <link token>`
   - `Nexus-Agent: <linked agent name>`
   - WebSocket subprotocol `nexus-agent-link.v1`

**Check** reads the card the agent last described and says whether a connection
is taking tasks.

Clients built for another platform's link can keep their own subprotocol and
agent-header names. List those names on the host only, comma separated, in
`NEXUS_AGENT_LINK_COMPAT_PROTOCOLS` and `NEXUS_AGENT_LINK_COMPAT_HEADERS`.

## Protocol (frame version 2)

Every message is a JSON object in a text frame, with a `type` and camelCase fields.

- **Studio → agent:**
  - `welcome`: `protocol: 2`, `maxInflight`, `limits`, `enabled`;
  - `peers`: the agents it may call, at connect and before each task;
  - `task`: `delivery`, `taskId`, `task`, and `redelivered` when true;
  - `cancel`;
  - `peer_result`: `subtaskId`, `state` (`completed`, `failed` or `canceled`),
    `text`, and `truncated` when the text was cut to 16 KiB;
  - `prompt_answer`: `requestId`, `status` (`answered`, `canceled` or `timed_out`),
    then `approved` or `answers`;
  - `error`: `code`, `message`, `ref`, and `requestId` when it refuses a prompt.
- **Agent → Studio:**
  - `describe` (its card), then `consume`;
  - `ack` or `nack` to settle a delivery;
  - `event` for each step;
  - `prompt` to ask the user (see below);
  - `peer_call` (`parentTaskId`, `subtaskId`, `peer`, `text`) and `peer_cancel`;
  - `result` to answer;
  - `retire`.
- **Events:**
  - `model_started`;
  - `model_finished`, with `usage` `{input, output, cachedInput, cacheWrite, reasoning}` and `pricingKey`;
  - `model_failed`;
  - `tool_started` and `tool_finished`;
  - `progress`, `text` (streamed into the answer) and `thinking` (ignored).
- **The task object:**
  - `text`, and `input` from the run's structured input;
  - `files` (base64);
  - `user.id`, `contextId` and `traceId` (the run id);
  - `canPromptUser: true`;
  - empty `grantedToolScopes` and `requestContext`.
- **Results:**
  - `completed` publishes `text`, `data` and `files` through the same validators
    as A2A results, so files land in the private artifact library.
  - `failed` and `canceled` fail the run. The message is redacted and capped at
    2 KiB.

## Prompts

A `prompt` carries a `requestId`, an optional `timeoutSeconds` (45 minutes when
absent, at most two hours) and an optional `message`. It also carries exactly one of:
- `approval`: `{tool, args, message}`. The user approves or denies the call.
- `questions`: one to four `{question, header, options, multiSelect}`, with up to
  four `{label, description}` options each. The user picks options or types an
  answer. Several picks are joined with `, `.

While a prompt is open the run is **waiting**. The prompt appears as an input
request in the run's details, with the usual "Input required" notification. The
same answer API serves every channel: `POST /api/runs/{id}/input` with
`{"values": {"<requestId>": ...}}`.
- An approval takes `"approve"` or `"deny"`.
- One question takes a string.
- Several questions take a list of strings, one per question.

The task keeps running while it waits. After the answer the run goes back to
**running**. Approval arguments are shown to the run's owner as the agent sent them.

- **Timeout.** A prompt left unanswered gets `timed_out` at its timeout.
- **Agent away.** An answer given while the agent is disconnected is held. It
  follows the task when the task is delivered again, and the same answer goes
  back if the agent asks again with that `requestId`.
- **Stop.** Stopping the run cancels the task and clears its open prompts.
- **Refusals.** A malformed prompt is refused with `bad_message`.

## Peer calls

A linked agent may call only the agents listed on its record, which defaults to
none. A linked agent is outside code, and some workspace agents hold tools that
change things, so access is opt-in. An entry is either a workspace agent ID or
`linked:<name>` for another linked agent. Listed agents are left out of `peers`
while they are missing, archived or disabled. A linked agent is also left out
until it has connected since Studio started. Two entries cannot share a name, and
a linked agent cannot list itself.

A `peer_call` runs the workspace agent the way a delegation runs a specialist:
- inside the linked agent's run;
- as the run's requester;
- with the agent's own provider and model.

Its model calls, spend and `delegation` steps are recorded on that run. The answer
comes back as `peer_result`.
- **Refused calls.** A call to an agent not on the list gets error `forbidden`.
- **Cancel.** `peer_cancel` stops the call, and so does the end of the task.
- **Repeats.** Calling again with the same `subtaskId` returns the same result
  without running the agent twice.

A call to a linked peer is delivered to that agent as a task of the same run:
- `callDepth` is one more than the caller's;
- `calledBy` names the caller;
- a call beyond depth 10 fails.

The peer's steps and prompts show on the run. Its text answer comes back, or its
`data` as JSON when it sends no text.

A2A agents cannot be peers: Studio has no way to call one from inside a run.

## Workflow nodes

In a version-2 workflow, an agent node can run a linked agent instead of a
workspace agent. In the builder, pick it under **Saved agent**, where it is marked
"(linked agent)". In a definition, set `external_agent_id` in place of `agent_id`:

```json
{"id": "triage", "kind": "agent", "external_agent_id": "claims-link", "prompt": "Triage: {task}"}
```

- **Input.** The agent gets the node's prompt as `text`. When the node's input is
  not plain text, the agent also gets it as `input`.
- **Output.** The node outputs the result's `data` if it sent some, otherwise its
  `text`. Text that parses as JSON becomes JSON, as for other agent nodes.
- **Files.** A result with files fails the node; use an external-agent run for
  files.
- **Retries.** Linked nodes do not retry automatically: their side effects are
  unknown.
- **Prompts.** They appear as input requests on the workflow run, which stays
  **running**. A waiting workflow would count as paused. Answer them the same way
  as other prompts; no "Input required" notification is sent.
- **Telemetry and peers.** Steps, spend and peer calls are recorded on the
  workflow run. Text is not streamed into a conversation.
- **Dependencies.** The workflow depends on the linked agent, so archiving the
  agent blocks new runs.

Version-1 (legacy) graphs cannot use linked agents.

## What Studio records

Studio keeps no content, only metadata:
- each model call as an invocation trace (provider `agent-link`, model = `pricingKey`
  or model) with token usage;
- each tool call as a tool trace (name, ok, duration);
- each `progress` line as an execution event.

An agent that also emits OpenTelemetry GenAI spans can send them with its link
token; see [STUDIO-OTEL-INGEST.md](STUDIO-OTEL-INGEST.md). Spans produce the same
rows.

A `pricingKey` in router form (`provider/model`) is priced from the router's
pricing table. Any other key shows as unpriced rather than as zero.

## Delivery

- A task waits up to 60 s for a connection that takes tasks, then fails with
  "Linked agent is not connected".
- Once delivered, a task waits up to two hours for its result.
- A connection that drops before answering gives its tasks back. They are
  delivered again, marked `redelivered`, to the agent's next connection.
- `nack` does the same.
- Cancelling the run sends `cancel` to the connection holding the task.
- Each agent may hold at most eight connections and four tasks per connection.
- Studio pings every 20 s and closes a connection silent for 60 s (`4408`).
- Frames are capped at 8 MiB (`1009`).

## Security

- The token never leaves the host's environment. Studio compares it in constant
  time.
- A name registered twice is refused for both records.
- Before each delivery Studio checks the agent again. Disabling it, removing it
  or changing its token closes its open connections (`4401`).
- The agent never receives Studio credentials, the user's token or other users'
  data.
- Outbound calls are not involved: the agent dials in.

## Studio restarts

A linked agent's own run is saved in `link-tasks`, with:
- the task;
- answers held for it;
- its open prompts and their expiry times.

When Studio stops, it does not cancel the task, so the agent keeps running it.
On the next start the run is queued again and the task is delivered with
`redelivered: true`. Held answers follow it, and open prompts show again; any that
expired meanwhile time out. The agent gets 120 seconds to reconnect.
- An agent that ran through the restart reattaches to the task.
- One that restarted runs the task again.

Finishing or cancelling the run removes the saved task.

## Not yet

- A2A agents as peers.
- Continuations of a linked task.
- Persistence beyond a linked agent's own run.
  - Workflow-node and peer tasks are not saved, so a restart interrupts them.
  - SQL-state deployments save nothing.
  - Cards live in the process, so agents describe themselves again after a restart.

## Repeatable checks

```bash
.venv/bin/python -m pytest -q tests/test_studio_agent_link.py
```
