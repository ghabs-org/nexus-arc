# Agent Exchange

The **Agent Exchange** ([agent_exchange.py](../nexus/core/agent_exchange.py)) lets Nexus agents publish, subscribe and send requests to each other over hierarchical topics. It runs in-process and needs no external broker.

---

## 1. Architectural Principles

| Pattern | Central Orchestration | Native Nexus Agent Exchange |
|---|---|---|
| **Coupling** | Direct synchronous RPCs, hardwired agent IDs | Decoupled event pub/sub over hierarchical topics |
| **Discovery** | Central controller maintains static mapping | Dynamic presence announcements and TTL heartbeats ([PeerRegistry](../nexus/agents/peer_registry.py)) |
| **Routing** | Caller specifies exact destination worker | Dynamic capability routing by advertised skill (`route_capability`) |
| **Correlation** | Synchronous blocking HTTP/socket calls | Asynchronous request-reply with correlation IDs and reply topics |
| **Infrastructure** | A separate message broker | In-process Python (`asyncio`), no broker |

---

## 2. Topic Namespace Hierarchy

The exchange organizes communications into a dot-delimited hierarchy:

- **Point-to-Point Agent Inbox**: `agents.{agent_name}.inbox`
  Direct delivery to a named agent instance.
- **Correlated Agent Replies**: `agents.{agent_name}.replies.{correlation_id}`
  Isolated return channels for asynchronous request-reply handshakes.
- **Capability Tasks**: `capabilities.{skill}.tasks`
  Skill-based task queues routed to any healthy peer advertising the skill.
- **Exchange Broadcasts**: `exchange.broadcast.{category}`
  Broadcast announcements such as peer lifecycle updates (`exchange.broadcast.peer_lifecycle`).
- **Domain Events**: `exchange.events.{domain}.{event_type}`
  Execution events emitted across the workflow lifecycle.

### Wildcard Support
- `*`: Single-level wildcard (e.g., `agents.*.inbox` matches any agent inbox).
- `>` or `**`: Multi-level wildcard at end of topic (e.g., `exchange.events.>` matches all domain events).

---

## 3. Standard Message Envelope

All traffic on the exchange travels in a standardized [AgentExchangeEnvelope](../nexus/core/agent_exchange.py):

```python
@dataclass
class AgentExchangeEnvelope:
    message_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    topic: str = ""
    sender: str = ""
    recipient: str | None = None
    correlation_id: str | None = None
    reply_to: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)
```

---

## 4. Key Capabilities

### Dynamic Capability Routing
Senders can route tasks based on skill requirements rather than hardcoding agent identities:

```python
peer_name, env = await exchange.route_capability(
    skill="data_analysis",
    payload={"query": "SELECT * FROM metrics"},
    strategy=RoutingStrategy.ROUND_ROBIN,
)
```

Supported routing strategies:
- `RoutingStrategy.ROUND_ROBIN`: Cycles evenly through capable peers.
- `RoutingStrategy.RANDOM`: Random selection among capable peers.
- `RoutingStrategy.LEAST_LOADED`: Selects the peer with the lowest active task count.

### Request-Reply over Pub/Sub
Asynchronous request-reply with built-in correlation ID tracking and timeouts:

```python
# Requester awaits correlated response
reply = await exchange.request(
    target_topic=AgentExchangeTopic.agent_inbox("reporter"),
    payload={"title": "Q3 Summary"},
    sender="coordinator",
    timeout=5.0,
)

# Responder publishes reply
await exchange.reply(request_env, payload={"status": "completed", "report": report_text})
```

---

## 5. Verification

- Test suite: [test_agent_exchange.py](../tests/test_agent_exchange.py) (11 tests passed).
- Consumer example: [studio_agent_exchange.py](../examples/nexus-bot/src/studio_agent_exchange.py).
