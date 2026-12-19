"""Tests for native Nexus Agent Exchange architecture."""

import asyncio
import pytest

from nexus.core.agent_exchange import (
    AgentExchange,
    AgentExchangeEnvelope,
    AgentExchangeTopic,
    ExchangeTimeoutError,
    NoCapablePeerError,
    RoutingStrategy,
)


def test_envelope_serialization():
    env = AgentExchangeEnvelope(
        topic="agents.worker-1.inbox",
        sender="coordinator",
        recipient="worker-1",
        correlation_id="corr-123",
        reply_to="agents.coordinator.replies.corr-123",
        payload={"task": "process_data", "batch": 42},
        metadata={"priority": "high"},
    )
    raw = env.to_dict()
    assert raw["topic"] == "agents.worker-1.inbox"
    assert raw["sender"] == "coordinator"
    assert raw["payload"]["batch"] == 42
    assert raw["metadata"]["priority"] == "high"

    reconstructed = AgentExchangeEnvelope.from_dict(raw)
    assert reconstructed.message_id == env.message_id
    assert reconstructed.topic == env.topic
    assert reconstructed.correlation_id == "corr-123"
    assert reconstructed.payload == env.payload


def test_topic_pattern_matching():
    matches = AgentExchangeTopic.matches

    # Exact matches
    assert matches("agents.alpha.inbox", "agents.alpha.inbox")
    assert not matches("agents.alpha.inbox", "agents.beta.inbox")

    # Single-level wildcard
    assert matches("agents.*.inbox", "agents.alpha.inbox")
    assert matches("agents.*.inbox", "agents.beta.inbox")
    assert not matches("agents.*.inbox", "agents.alpha.outbox")
    assert not matches("agents.*.inbox", "agents.sub.alpha.inbox")

    # Multi-level wildcard
    assert matches("exchange.events.>", "exchange.events.workflow.started")
    assert matches("exchange.events.>", "exchange.events.agent.step.failed")
    assert not matches("exchange.events.>", "agents.alpha.inbox")
    assert matches("exchange.broadcast.>", "exchange.broadcast.peer_lifecycle")
    assert matches(">", "any.depth.topic.whatsoever")
    assert matches("*", "single")


@pytest.mark.asyncio
async def test_exchange_pub_sub_choreography():
    exchange = AgentExchange()
    received_inbox = []
    received_all_events = []

    def handle_inbox(env: AgentExchangeEnvelope):
        received_inbox.append(env)

    async def handle_events(env: AgentExchangeEnvelope):
        received_all_events.append(env)

    sub1 = exchange.subscribe("agents.*.inbox", handle_inbox)
    sub2 = exchange.subscribe("exchange.events.>", handle_events)

    # Publish to agent inbox
    env1 = AgentExchangeEnvelope(topic="agents.alpha.inbox", payload={"cmd": "run"})
    count1 = await exchange.publish(env1)
    assert count1 == 1
    assert len(received_inbox) == 1
    assert len(received_all_events) == 0

    # Publish to exchange events
    env2 = AgentExchangeEnvelope(topic="exchange.events.audit.log", payload={"action": "login"})
    count2 = await exchange.publish(env2)
    assert count2 == 1
    assert len(received_inbox) == 1
    assert len(received_all_events) == 1

    # Unsubscribe
    assert exchange.unsubscribe(sub1) is True
    await exchange.publish(env1)
    assert len(received_inbox) == 1  # No new messages delivered

    exchange.close()


@pytest.mark.asyncio
async def test_dynamic_capability_routing():
    exchange = AgentExchange()

    # Register peers with capabilities
    exchange.register_peer("coder-1", "Python dev", skills=["python", "fastapi"])
    exchange.register_peer("coder-2", "Python dev 2", skills=["python", "django"])
    exchange.register_peer("reviewer", "Code Reviewer", skills=["review", "audit"])

    # Verify peer discovery
    python_peers = exchange.get_active_peers(skill="python")
    assert len(python_peers) == 2
    assert {p.name for p in python_peers} == {"coder-1", "coder-2"}

    review_peers = exchange.get_active_peers(skill="review")
    assert len(review_peers) == 1
    assert review_peers[0].name == "reviewer"

    # Route with round robin
    inbox_coder1 = []
    inbox_coder2 = []
    exchange.subscribe("agents.coder-1.inbox", lambda env: inbox_coder1.append(env))
    exchange.subscribe("agents.coder-2.inbox", lambda env: inbox_coder2.append(env))

    peer_a, env_a = await exchange.route_capability(
        skill="python",
        payload={"task": "write_api"},
        strategy=RoutingStrategy.ROUND_ROBIN,
    )
    peer_b, env_b = await exchange.route_capability(
        skill="python",
        payload={"task": "write_db"},
        strategy=RoutingStrategy.ROUND_ROBIN,
    )

    assert {peer_a, peer_b} == {"coder-1", "coder-2"}
    assert len(inbox_coder1) == 1
    assert len(inbox_coder2) == 1

    # Route with missing capability raises NoCapablePeerError
    with pytest.raises(NoCapablePeerError, match="No active peer available"):
        await exchange.route_capability("quantum_computing", {"task": "simulate"})

    exchange.close()


@pytest.mark.asyncio
async def test_request_reply_correlation():
    exchange = AgentExchange()

    async def service_worker(env: AgentExchangeEnvelope):
        # Service responder: compute reply and send back to envelope.reply_to
        req_val = env.payload.get("number", 0)
        await exchange.reply(env, payload={"result": req_val * 2})

    exchange.subscribe("agents.math-service.inbox", service_worker)

    # Issue request and await correlated reply
    response = await exchange.request(
        target_topic="agents.math-service.inbox",
        payload={"number": 21},
        sender="client-agent",
        timeout=2.0,
    )

    assert response is not None
    assert response.payload["result"] == 42
    assert response.recipient == "client-agent"
    assert response.correlation_id is not None

    exchange.close()


@pytest.mark.asyncio
async def test_request_reply_timeout():
    exchange = AgentExchange(default_timeout=0.2)

    # Target topic with no responder subscribed
    with pytest.raises(ExchangeTimeoutError, match="timed out"):
        await exchange.request(
            target_topic="agents.silent-service.inbox",
            payload={"ping": True},
            timeout=0.1,
        )

    exchange.close()


@pytest.mark.asyncio
async def test_direct_send_and_broadcast():
    exchange = AgentExchange()
    direct_msgs = []
    broadcast_msgs = []

    exchange.subscribe("agents.alpha.inbox", lambda env: direct_msgs.append(env))
    exchange.subscribe("exchange.broadcast.system", lambda env: broadcast_msgs.append(env))

    await exchange.send("alpha", {"type": "direct_ping"}, sender="beta")
    assert len(direct_msgs) == 1
    assert direct_msgs[0].sender == "beta"
    assert direct_msgs[0].payload["type"] == "direct_ping"

    await exchange.broadcast("system", {"notice": "restarting"})
    assert len(broadcast_msgs) == 1
    assert broadcast_msgs[0].payload["notice"] == "restarting"

    exchange.close()


@pytest.mark.asyncio
async def test_peer_lifecycle_and_unregistration():
    exchange = AgentExchange()
    lifecycle_events = []

    exchange.subscribe(
        AgentExchangeTopic.broadcast("peer_lifecycle"),
        lambda env: lifecycle_events.append(env.payload),
    )

    exchange.register_peer("worker-node", "Worker Node", skills=["compute"])
    # Give asyncio event loop tick to deliver background broadcast
    await asyncio.sleep(0.01)

    assert any(
        e.get("event") == "peer_registered" and e.get("name") == "worker-node"
        for e in lifecycle_events
    )

    assert exchange.unregister_peer("worker-node") is True
    await asyncio.sleep(0.01)

    assert any(
        e.get("event") == "peer_removed" and e.get("name") == "worker-node"
        for e in lifecycle_events
    )

    assert exchange.get_active_peers(skill="compute") == []
    exchange.close()


@pytest.mark.asyncio
async def test_least_loaded_routing_strategy():
    exchange = AgentExchange()
    exchange.register_peer("worker-a", "Worker A", skills=["batch"])
    exchange.register_peer("worker-b", "Worker B", skills=["batch"])

    # First task to worker-a
    peer1, _ = await exchange.route_capability(
        skill="batch",
        payload={"job": 1},
        strategy=RoutingStrategy.LEAST_LOADED,
    )
    # Second task should go to worker-b because worker-a has 1 task
    peer2, _ = await exchange.route_capability(
        skill="batch",
        payload={"job": 2},
        strategy=RoutingStrategy.LEAST_LOADED,
    )
    assert {peer1, peer2} == {"worker-a", "worker-b"}

    exchange.close()


@pytest.mark.asyncio
async def test_reply_error_conditions():
    exchange = AgentExchange()

    # Envelope missing reply_to
    env_no_reply_to = AgentExchangeEnvelope(topic="agents.test.inbox", correlation_id="c1")
    with pytest.raises(ValueError, match="no reply_to"):
        await exchange.reply(env_no_reply_to, {"msg": "hello"})

    # Envelope missing correlation_id
    env_no_corr = AgentExchangeEnvelope(topic="agents.test.inbox", reply_to="reply.topic")
    with pytest.raises(ValueError, match="no correlation_id"):
        await exchange.reply(env_no_corr, {"msg": "hello"})

    exchange.close()


@pytest.mark.asyncio
async def test_publish_dict_and_missing_topic():
    exchange = AgentExchange()
    received = []
    exchange.subscribe("test.topic", lambda env: received.append(env))

    await exchange.publish({"topic": "test.topic", "payload": {"foo": "bar"}})
    assert len(received) == 1
    assert received[0].payload == {"foo": "bar"}

    with pytest.raises(ValueError, match="without a topic"):
        await exchange.publish(AgentExchangeEnvelope(topic=""))

    exchange.close()

