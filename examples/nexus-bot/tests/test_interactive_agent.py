from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_messages_reach_the_command_router(monkeypatch):
    from nexus.core.handlers import hands_free_routing_handler
    from src import interactive_agent

    routed = []

    async def route(ctx, deps):
        routed.append((ctx, deps))

    monkeypatch.setattr(hands_free_routing_handler, "route_hands_free_text", route)
    handlers = []
    plugin = SimpleNamespace(register_message_handler=handlers.append)
    router = SimpleNamespace(
        hands_free_deps="deps", bind_plugin=lambda _plugin: None, build_context=lambda **data: data
    )

    interactive_agent._bind_handlers(plugin, router)
    await handlers[0](user_id="1", text="hello")

    assert routed[0][1] == "deps"
    assert (routed[0][0]["user_id"], routed[0][0]["text"]) == ("1", "hello")
