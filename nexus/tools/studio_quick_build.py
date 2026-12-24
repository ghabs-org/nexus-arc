"""MCP-first client for a trusted shared Studio origin. No retries after dispatch."""

import asyncio
import json
from importlib.util import find_spec
from urllib.parse import urlsplit

import requests

from nexus.core.studio_quick_build_api import API_PATH, MCP_PATH
from nexus.tools.mcp_remote import remote_mcp


def _post(url, headers, arguments):
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            url, headers=headers, json=arguments, timeout=30, allow_redirects=False
        )
        response.raise_for_status()
        if response.status_code != 202:
            raise ValueError("Expected a Quick Build receipt from Studio")
        return response.json()


async def create_quick_build(origin, token, arguments, *, api_only=False):
    """Use one stable request_id; never fall back after starting an MCP tool call."""
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Expected a trusted HTTPS Studio origin without credentials or path")
    base = origin.rstrip("/")
    headers = {"Authorization": "Bearer " + token}
    if not api_only and find_spec("mcp") is not None:
        tools = await remote_mcp(base + MCP_PATH, headers=headers)
        if any(tool["name"] == "create_quick_build" for tool in tools):
            return json.loads(
                await remote_mcp(
                    base + MCP_PATH, headers=headers, tool="create_quick_build", arguments=arguments
                )
            )
    return await asyncio.to_thread(_post, base + API_PATH, headers, arguments)
