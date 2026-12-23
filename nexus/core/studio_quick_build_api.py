"""Draft-only Quick Build operations shared by MCP and the authenticated HTTP API."""

import json

from nexus.adapters.ai.base import EFFORT_LEVELS
from nexus.core.quick_build import BUILD_PROVIDERS, request_draft, requested_draft
from nexus.core.studio_mcp_server import StudioMCPServer
from nexus.core.studio_openapi import _validate

MCP_PATH = "/api/quick-build/mcp"
API_PATH = "/api/quick-build"
_REQUEST_ID = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{0,149}$", "maxLength": 150}
_CREATE = {
    "type": "object",
    "properties": {
        "request_id": _REQUEST_ID,
        "task": {"type": "string", "minLength": 1, "maxLength": 16000, "pattern": r"\S"},
        "provider": {"type": "string", "enum": [*BUILD_PROVIDERS, "auto"]},
        "model": {"type": "string", "maxLength": 200, "pattern": r"\S"},
        "effort": {"type": "string", "enum": list(EFFORT_LEVELS)},
    },
    "required": ["request_id", "task"],
    "additionalProperties": False,
}
_GET = {
    "type": "object",
    "properties": {"request_id": _REQUEST_ID},
    "required": ["request_id"],
    "additionalProperties": False,
}


class QuickBuildAPI(StudioMCPServer):
    instructions = (
        "Create a draft only. Submit once with a stable request_id, then poll get_quick_build. "
        "Review, applying changes and activation remain in Studio."
    )

    def authorize_actor(self, actor):
        if not self.studio.team or not actor or not actor.get("token_id"):
            raise PermissionError("A Studio API token is required")
        self.studio.team.authorize(actor, "/api/builds")

    @staticmethod
    def tools(record):
        return [
            {
                "name": "create_quick_build",
                "description": "Generate a new Quick Build draft. May incur model costs. Never applies it.",
                "inputSchema": _CREATE,
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "get_quick_build",
                "description": "Check draft generation by request_id using the same API token.",
                "inputSchema": _GET,
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
        ]

    def call(self, actor, spec, arguments):
        try:
            result = self.submit(actor, arguments, lookup=spec["name"] == "get_quick_build")
        except (ValueError, PermissionError, FileNotFoundError):
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Check inputs, permissions and the original request_id in Studio before retrying.",
                    }
                ],
            }
        return {
            "isError": False,
            "content": [{"type": "text", "text": json.dumps(result)}],
            "structuredContent": result,
        }

    def submit(self, actor, args, *, lookup=False):
        self.authorize_actor(actor)
        _validate({}, _GET if lookup else _CREATE, args)
        if lookup:
            return requested_draft(self.studio, actor, args["request_id"])
        return request_draft(self.studio, actor, args)
