# Linked agents (agent link)

A linked agent needs no public endpoint. It opens one WebSocket **to** Studio,
describes itself and takes tasks over that connection. This suits agents on a
laptop, behind NAT or inside a notebook. A2A external agents work the other way
round: Studio calls their HTTP service (see
[rich external-agent tasks](STUDIO-M6-A2A-CLIENT.md)).

A linked agent is an external agent with **Connection → Agent link**, so it runs
wherever external agents run: **External agents → Run task**, the run API with
`kind: "external"`, launch lifecycle, ownership and team visibility.

## Setup

1. Put a long random link token in an environment variable on the Studio host,
   for example `CLAIMS_LINK_TOKEN`.
2. Under **External agents**, create an agent with **Connection → Agent link**,
   the **Linked agent name** the agent will present (letters, digits, `.`, `_`,
   `-`) and the token's environment variable. Enable it.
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
  - `peers`: always empty;
  - `task`: `delivery`, `taskId`, `task`, and `redelivered` when true;
  - `cancel`;
  - `prompt_answer`;
  - `error`: `code`, `message`, `ref`.
- **Agent → Studio:**
  - `describe` (its card), then `consume`;
  - `ack` or `nack` to settle a delivery;
  - `event` for each step;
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
  - `canPromptUser: false`;
  - empty `grantedToolScopes` and `requestContext`.
- **Results:**
  - `completed` publishes `text`, `data` and `files` through the same validators
    as A2A results, so files land in the private artifact library.
  - `failed` and `canceled` fail the run. The message is redacted and capped at
    2 KiB.

## What Studio records

Studio keeps no content, only metadata:
- each model call as an invocation trace (provider `agent-link`, model = `pricingKey`
  or model) with token usage;
- each tool call as a tool trace (name, ok, duration);
- each `progress` line as an execution event.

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

## Not yet

- Prompts (approvals and questions) and peer calls: every task says
  `canPromptUser: false`, and `peer_call` is refused `peer_unavailable`.
- Workflow agent nodes.
- Continuations of a linked task.
- Persistence: open tasks and cards live in the Studio process, so a restart
  loses them and the agent describes itself again.

## Repeatable checks

```bash
.venv/bin/python -m pytest -q tests/test_studio_agent_link.py
```
