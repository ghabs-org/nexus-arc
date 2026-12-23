"""Exercise the MCP-first client without a network or real API credentials."""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from nexus.tools import studio_quick_build as client

ORIGIN = "https://studio.example.test"
ARGS = {"request_id": "draft-1", "task": "Summarize the intake notes"}
RESULT = {"run_id": "run1", "build_id": "build1", "status": "queued"}
TOOLS = [{"name": "create_quick_build"}]


@pytest.fixture
def transports(monkeypatch):
    discover = AsyncMock(side_effect=[TOOLS, json.dumps(RESULT)])
    post = Mock(return_value=RESULT)
    monkeypatch.setattr(client, "find_spec", lambda name: True)
    monkeypatch.setattr(client, "remote_mcp", discover)
    monkeypatch.setattr(client, "_post", post)
    return discover, post


async def test_prefers_mcp_and_never_replays_after_submit(transports):
    mcp, post = transports
    assert await client.create_quick_build(ORIGIN, "fixture", ARGS) == RESULT
    assert mcp.await_args.kwargs["arguments"] == ARGS
    assert mcp.await_args.kwargs["tool"] == "create_quick_build"
    mcp.side_effect = [TOOLS, ValueError("lost reply")]
    with pytest.raises(ValueError, match="lost reply"):
        await client.create_quick_build(ORIGIN, "fixture", ARGS)
    post.assert_not_called()


@pytest.mark.parametrize("mode", ["no-sdk", "no-tool", "api-only"])
async def test_rest_fallback_before_dispatch(transports, mode, monkeypatch):
    mcp, post = transports
    if mode == "no-sdk":
        monkeypatch.setattr(client, "find_spec", lambda name: None)
    mcp.side_effect = [[]]
    assert (
        await client.create_quick_build(ORIGIN, "fixture", ARGS, api_only=mode == "api-only")
        == RESULT
    )
    assert mcp.await_count == int(mode == "no-tool")
    post.assert_called_once_with(
        ORIGIN + "/api/quick-build", {"Authorization": "Bearer fixture"}, ARGS
    )


async def test_no_insecure_origin_or_silent_auth_downgrade(transports):
    mcp, post = transports
    for url in (
        "http://studio.example.test",
        "https://user@studio.example.test",
        "https://studio.example.test/path",
    ):
        with pytest.raises(ValueError):
            await client.create_quick_build(url, "fixture", ARGS)
    mcp.assert_not_awaited()
    mcp.side_effect = ValueError("access denied")
    with pytest.raises(ValueError, match="access denied"):
        await client.create_quick_build(ORIGIN, "fixture", ARGS)
    post.assert_not_called()


def test_rest_rejects_redirects(monkeypatch):
    session = Mock()
    session.post.return_value.status_code = 307
    factory = Mock()
    factory.return_value.__enter__ = Mock(return_value=session)
    factory.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(client.requests, "Session", factory)
    with pytest.raises(ValueError):
        client._post(ORIGIN + "/api/quick-build", {}, ARGS)
    assert session.post.call_args.kwargs["allow_redirects"] is False
    assert session.trust_env is False
