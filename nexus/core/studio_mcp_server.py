"""Stateless MCP Streamable HTTP gateway over Studio's shared A2A task service.

Only the selected bearer entrypoint is exposed. Polling, cancellation and human
input use the same durable tasks as A2A. Approval gates remain in Nexus Studio.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta

from nexus.connectors.run_as import (
    DelegationGrant,
    RunAsContext,
    resolve_mode,
    run_as_authority,
)
from nexus.core.studio_a2a_server import A2AError
from nexus.core.studio_catalog import KINDS as CATALOG_KINDS
from nexus.core.studio_catalog import _text
from nexus.core.trace_context import current_trace_id

UNIFIED_MCP_TOKEN_ENV = "NEXUS_STUDIO_MCP_TOKEN"
_ALL_LIST_KINDS = ("agents", "workflows", *CATALOG_KINDS)

# Least Studio team role for every unified tool. A tool missing from this map is
# refused, so adding one forces an explicit decision. Record ownership is checked
# separately in `_call_unified_tool`.
UNIFIED_TOOL_ROLES = {
    **dict.fromkeys(
        (
            "studio_status",
            "list_catalog",
            "get_catalog_item",
            "list_runs",
            "get_run",
            "a2a_list_targets",
            "a2a_get_task",
            "list_evaluation_reports",
            "get_evaluation_report",
            "list_linked_agents",
            "list_run_as_grants",
            "linkedin_auth_status",
            "get_cancel_status",
            "guardrails_status",
        ),
        "viewer",
    ),
    **dict.fromkeys(
        (
            "start_run",
            "create_quick_build",
            "cancel_run",
            "a2a_send_message",
            "entrypoint_submit_task",
            "entrypoint_get_task",
            "entrypoint_cancel_task",
            "entrypoint_provide_input",
            "create_run_as_grant",
            "revoke_run_as_grant",
            "linkedin_publish",
            "agent_memory_get",
            "agent_memory_list",
            "agent_memory_usage",
            "agent_memory_audit",
            "list_volumes",
            "volume_list_files",
            "volume_read_file",
        ),
        "operator",
    ),
    **dict.fromkeys(
        (
            "agent_memory_put",
            "agent_memory_delete",
            "create_volume",
            "delete_volume",
            "volume_write_file",
            "volume_delete_file",
            "volume_copy_file",
            "save_agent",
            "save_workflow",
            "save_catalog_item",
            "archive_catalog_item",
        ),
        "builder",
    ),
}


class StudioMCPServer:
    instructions = (
        "Only this explicitly configured target is exposed. Submit once with a stable request_id "
        "and poll its task. Human approval remains in Nexus Studio."
    )

    def __init__(self, studio):
        self.studio = studio
        self._sessions: dict[str, threading.Event] = {}
        self._sessions_lock = threading.Lock()

    def create_session(self, *, scoped=False) -> str:
        session_id = ("ghabs-" if scoped else "") + uuid.uuid4().hex
        with self._sessions_lock:
            self._sessions[session_id] = threading.Event()
        return session_id

    def has_session(self, session_id: str) -> bool:
        with self._sessions_lock:
            return session_id in self._sessions

    def session_event(self, session_id: str) -> threading.Event | None:
        with self._sessions_lock:
            return self._sessions.get(session_id)

    def close_session(self, session_id: str) -> bool:
        with self._sessions_lock:
            evt = self._sessions.pop(session_id, None)
        if evt is not None:
            evt.set()
            return True
        return False

    def authorize(self, identity, bearer, *, principal_id=None):
        record = self.studio.catalog.get("entrypoints", identity)
        if not record["data"].get("mcp_enabled") or not self.studio.operations.authorize_entrypoint(
            identity, bearer
        ):
            raise PermissionError("MCP entrypoint authorization required")
        if self.studio.team:
            self.studio.team.assert_execution(record.get("owner_id"))
        owner_id = record.get("owner_id")
        if owner_id:
            ctx = RunAsContext(
                principal_id=str(principal_id or owner_id),
                acting_for=str(owner_id),
                actor_kind="agent",
                scopes=frozenset({"mcp.entrypoint.invoke"}),
                workflow_id=f"entrypoint:{identity}",
            )
            run_as_authority.authorize(ctx, connector="mcp", action="entrypoint.invoke")
        return record

    def authorize_unified(self, bearer, *, actor=None):
        from nexus.core.studio_ghabs import authenticate

        profile = authenticate(self.studio.team, str(bearer or "").strip(), actor)
        if profile:
            return {"principal_id": "ghabs", "actor": profile, "operator_token": False}
        expected = os.getenv(UNIFIED_MCP_TOKEN_ENV, "").strip()
        token = str(bearer or "").strip()
        if expected and token and hmac.compare_digest(token, expected):
            principal = (
                actor.get("nexus_id") if isinstance(actor, dict) and actor.get("nexus_id") else None
            )
            return {
                "principal_id": principal or "mcp-operator",
                "actor": actor,
                "operator_token": True,
            }
        if actor:
            principal = actor.get("nexus_id") if isinstance(actor, dict) else None
            return {
                "principal_id": principal or "mcp-operator",
                "actor": actor,
                "operator_token": False,
            }
        raise PermissionError("Unified MCP authorization required")

    def _member(self, actor):
        """The signed-in team member to authorize, or None for the operator token.

        A member's own role applies even when the operator token is also sent.
        """
        return actor if self.studio.team and actor else None

    def _require_role(self, actor, role, action="This action"):
        from nexus.core.studio_team import ROLES, TeamAccessError

        member = self._member(actor)
        if member and ROLES[member["role"]] < ROLES[role]:
            raise TeamAccessError(f"{action} requires the {role} role")

    def _authorize_tool(self, name, arguments, actor):
        role = UNIFIED_TOOL_ROLES.get(name)
        if role is None:
            raise PermissionError("Tool has no access policy")
        self._require_role(actor, role, f"Tool {name}")
        member = self._member(actor)
        if member and name in {"save_catalog_item", "archive_catalog_item"}:
            # Connectors, entrypoints and external agents need the owner role.
            self.studio.team.authorize(member, f"/api/catalog/{arguments['kind']}")

    def _private(self, record, actor):
        member = self._member(actor)
        if member and not self.studio.team.visible(record, member):
            raise PermissionError("Resource is private to another user")
        return record

    def _visible(self, records, actor):
        member = self._member(actor)
        if not member:
            return records
        return [item for item in records if self.studio.team.visible(item, member)]

    def _visible_records(self, collection, limit, actor):
        member = self._member(actor)
        if not member:
            return self.studio.records(collection, limit=limit)
        return self.studio.records(
            collection, limit=limit, keep=lambda item: self.studio.team.visible(item, member)
        )

    def _assert_grant_party(self, actor, *identities):
        """Members manage grants on their own account; owners manage the workspace's."""
        member = self._member(actor)
        if member and member["role"] != "owner" and member["nexus_id"] not in identities:
            raise PermissionError("This run-as grant belongs to another account")

    def _assert_connector_account(self, context, connector, action, actor):
        """Members never reach another account's connector without a grant.

        Deployment-wide run-as mode may only audit denials; that rollout setting
        does not extend to signed-in members choosing the account themselves.
        """
        if self._member(actor):
            decision = run_as_authority.decide(context, connector=connector, action=action)
            if not decision.allowed:
                raise PermissionError(decision.reason)

    @staticmethod
    def tools(record):
        return [
            {
                "name": "submit_task",
                "description": "Start the configured Nexus agent/workflow task. Reuse request_id only to recover the same submission; poll using get_task. "
                + record["description"],
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "maxLength": 16000},
                        "request_id": {"type": "string", "maxLength": 150},
                        "context_id": {"type": "string", "maxLength": 200},
                        "input": {"description": "Optional structured workflow input"},
                        "files": {
                            "type": "array",
                            "maxItems": 5,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "maxLength": 200},
                                    "bytes": {"type": "string"},
                                },
                                "required": ["name", "bytes"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["task", "request_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "get_task",
                "description": "Inspect an existing task without submitting or repeating work",
                "inputSchema": {
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "cancel_task",
                "description": "Request task cancellation. Already-started external effects can still complete; cancellation does not undo them.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"task_id": {"type": "string"}},
                    "required": ["task_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "provide_input",
                "description": "Continue a task awaiting typed user input. Approval gates must be reviewed in Nexus Studio.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "request_id": {"type": "string", "maxLength": 150},
                        "input": {},
                    },
                    "required": ["task_id", "request_id", "input"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
        ]

    def dispatch(self, record, request):
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
        ):
            raise A2AError(-32600, "Expected a JSON-RPC object")
        method, params = request["method"], request.get("params", {})
        if not isinstance(params, dict):
            raise A2AError(-32602, "Parameters must be an object")
        if method.startswith("notifications/") and "id" not in request:
            return None
        if type(request.get("id")) not in {str, int}:
            raise A2AError(-32600, "Request ID must be a string or integer")
        if method == "initialize":
            return {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "nexus-studio", "version": "1.0.0"},
                "instructions": self.instructions,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.tools(record)}
        if method != "tools/call":
            raise A2AError(-32601, "Method not supported")
        name, arguments = params.get("name"), params.get("arguments", {})
        spec = next((tool for tool in self.tools(record) if tool["name"] == name), None)
        if spec is None:
            raise A2AError(-32602, "Tool not found")
        return self.call(record, spec, arguments)

    def call(self, record, spec, arguments):
        from nexus.core.studio_openapi import _validate

        name = spec["name"]
        try:
            _validate({}, spec["inputSchema"], arguments)
            if name in {"submit_task", "provide_input"}:
                request_id = _text(arguments["request_id"], "Request ID", 150)
                message = {"role": "user", "messageId": "mcp-" + request_id, "parts": []}
                if name == "submit_task" and arguments.get("context_id"):
                    message["contextId"] = _text(arguments["context_id"], "Context ID", 200)
                if "task" in arguments:
                    message["parts"].append({"kind": "text", "text": arguments["task"]})
                if "input" in arguments:
                    # A2A's structured part supports object/list. Wrap scalars
                    # for initial workflow input; typed continuations unwrap below.
                    value = arguments["input"]
                    if not isinstance(value, (dict, list)):
                        if name == "provide_input" and isinstance(value, str):
                            message["parts"].append({"kind": "text", "text": value})
                        elif name == "provide_input" and type(value) in {int, float, bool}:
                            message["parts"].append(
                                {"kind": "data", "data": {"_mcp_scalar": value}}
                            )
                        else:
                            raise ValueError("Structured task input must be an object or array")
                    else:
                        message["parts"].append({"kind": "data", "data": value})
                for file in arguments.get("files", []):
                    message["parts"].append(
                        {"kind": "file", "file": {"name": file["name"], "bytes": file["bytes"]}}
                    )
                if name == "provide_input":
                    message["taskId"] = arguments["task_id"]
                identity = self.studio.a2a.send(record, {"message": message}, "0.3")
                result = self.studio.a2a.task(record, identity, "0.3")
            else:
                identity = arguments["task_id"]
                result = self.studio.a2a.task(record, identity, "0.3")
                if name == "cancel_task":
                    actor = (
                        {
                            "nexus_id": record["owner_id"],
                            "role": self.studio.team.bindings[record["owner_id"]],
                        }
                        if self.studio.team
                        else None
                    )
                    self.studio.cancel_run(identity, actor)
                    result = self.studio.a2a.task(record, identity, "0.3")
            return {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                "structuredContent": result,
                "isError": False,
            }
        except (ValueError, PermissionError, FileNotFoundError):
            # Do not leak SDK credentials, other task IDs or raw account errors.
            return {
                "content": [
                    {
                        "type": "text",
                        "text": "Task action failed. Review its ID, required input, permissions and Activity before resubmitting.",
                    }
                ],
                "isError": True,
            }

    @staticmethod
    def unified_tools():
        from nexus.adapters.ai.base import EFFORT_LEVELS
        from nexus.core.quick_build import BUILD_PROVIDERS

        kind_schema = {"type": "string", "enum": list(_ALL_LIST_KINDS)}
        return [
            {
                "name": "studio_status",
                "description": "Return Studio mode, run-as enforcement mode, active trace ID, and resource counts.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "list_catalog",
                "description": "List Studio agents, workflows, or catalog resources (prompts, skills, artifacts, toolsets, evaluations, datasets, evaluators, experiments, schedules, connectors, entrypoints, models, externalagents, decisionmodels).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "kind": kind_schema,
                        "archived": {"type": "boolean"},
                    },
                    "required": ["kind"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "get_catalog_item",
                "description": "Fetch a single agent, workflow, or catalog item by kind and ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "kind": kind_schema,
                        "id": {"type": "string"},
                        "archived": {"type": "boolean"},
                    },
                    "required": ["kind", "id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "list_runs",
                "description": "List recent Studio runs.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100}},
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "get_run",
                "description": "Inspect a single Studio run by ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"run_id": {"type": "string"}},
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "start_run",
                "description": "Queue a Studio agent (chat) or workflow run.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_kind": {"type": "string", "enum": ["agent", "workflow"]},
                        "target_id": {"type": "string"},
                        "task": {"type": "string", "maxLength": 16000},
                        "provider": {"type": "string"},
                        "session_id": {"type": "string", "maxLength": 96},
                        "context_id": {"type": "string", "maxLength": 200},
                        "input": {},
                    },
                    "required": ["target_kind", "target_id", "task"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "create_quick_build",
                "description": "Generate a Quick Build draft from a plain description. May incur model costs. "
                "Never saves or activates anything: a person reviews and applies the draft in Studio. "
                "Reuse request_id only to recover the same submission; poll run_id with get_run.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "request_id": {"type": "string", "minLength": 1, "maxLength": 150},
                        "task": {"type": "string", "minLength": 1, "maxLength": 16000},
                        "provider": {"type": "string", "enum": [*BUILD_PROVIDERS, "auto"]},
                        "model": {"type": "string", "maxLength": 200},
                        "effort": {"type": "string", "enum": list(EFFORT_LEVELS)},
                    },
                    "required": ["request_id", "task"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "a2a_list_targets",
                "description": "List Studio agents and workflows explicitly exposed via A2A, including their card and endpoint URLs.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_kind": {"type": "string", "enum": ["agent", "workflow"]},
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "a2a_send_message",
                "description": "Send a message or run task to an A2A-exposed Studio agent or workflow. Reuse context_id across calls for multi-turn agent chat.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_kind": {"type": "string", "enum": ["agent", "workflow"]},
                        "target_id": {"type": "string"},
                        "task": {"type": "string", "maxLength": 16000},
                        "request_id": {"type": "string", "maxLength": 150},
                        "context_id": {"type": "string", "maxLength": 200},
                        "input": {},
                        "blocking": {"type": "boolean"},
                    },
                    "required": ["target_kind", "target_id", "task", "request_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "a2a_get_task",
                "description": "Inspect an A2A task on an exposed Studio agent or workflow, including optional multi-turn message history.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target_kind": {"type": "string", "enum": ["agent", "workflow"]},
                        "target_id": {"type": "string"},
                        "task_id": {"type": "string"},
                        "history_length": {"type": "integer", "minimum": 0, "maximum": 100},
                    },
                    "required": ["target_kind", "target_id", "task_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "cancel_run",
                "description": "Request cancellation of a Studio run.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"run_id": {"type": "string"}},
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "entrypoint_submit_task",
                "description": "Submit a durable A2A task to a configured Studio entrypoint.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "entrypoint_id": {"type": "string"},
                        "task": {"type": "string", "maxLength": 16000},
                        "request_id": {"type": "string", "maxLength": 150},
                        "context_id": {"type": "string", "maxLength": 200},
                        "input": {"description": "Optional structured workflow input"},
                        "files": {
                            "type": "array",
                            "maxItems": 5,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string", "maxLength": 200},
                                    "bytes": {"type": "string"},
                                },
                                "required": ["name", "bytes"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["entrypoint_id", "task", "request_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "entrypoint_get_task",
                "description": "Inspect an A2A task submitted to an entrypoint.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "entrypoint_id": {"type": "string"},
                        "task_id": {"type": "string"},
                    },
                    "required": ["entrypoint_id", "task_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "entrypoint_cancel_task",
                "description": "Cancel an A2A task submitted to an entrypoint.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "entrypoint_id": {"type": "string"},
                        "task_id": {"type": "string"},
                    },
                    "required": ["entrypoint_id", "task_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "entrypoint_provide_input",
                "description": "Continue an entrypoint task awaiting typed user input.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "entrypoint_id": {"type": "string"},
                        "task_id": {"type": "string"},
                        "request_id": {"type": "string", "maxLength": 150},
                        "input": {},
                    },
                    "required": ["entrypoint_id", "task_id", "request_id", "input"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "list_evaluation_reports",
                "description": "List recent Studio evaluation reports.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100}},
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "get_evaluation_report",
                "description": "Fetch a single evaluation report by ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"report_id": {"type": "string"}},
                    "required": ["report_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "list_linked_agents",
                "description": "List external agents registered for Agent Link and their live connection status.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "list_run_as_grants",
                "description": "List run-as delegation grants.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "grantor": {"type": "string"},
                        "grantee": {"type": "string"},
                        "include_expired": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "create_run_as_grant",
                "description": "Create a persistent run-as delegation grant.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "grantor": {"type": "string"},
                        "grantee": {"type": "string"},
                        "scopes": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                        "ttl_seconds": {"type": "number"},
                        "expires_at": {"type": "string"},
                        "grant_id": {"type": "string"},
                    },
                    "required": ["grantor", "grantee", "scopes"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "revoke_run_as_grant",
                "description": "Revoke a run-as delegation grant by ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"grant_id": {"type": "string"}},
                    "required": ["grant_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "linkedin_auth_status",
                "description": "Check stored LinkedIn connector auth status for a Nexus user ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"nexus_id": {"type": "string"}},
                    "required": ["nexus_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "linkedin_publish",
                "description": "Publish or dry-run a LinkedIn text post through the run-as enforced connector.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "campaign_id": {"type": "string"},
                        "nexus_id": {"type": "string"},
                        "dry_run": {"type": "boolean"},
                        "idempotency_key": {"type": "string"},
                    },
                    "required": ["content", "campaign_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "agent_memory_put",
                "description": "Store a key/value entry in an agent's capped, audited memory store.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {"type": "string"},
                        "key": {"type": "string"},
                        "value": {"type": "string"},
                    },
                    "required": ["agent_id", "key", "value"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "agent_memory_get",
                "description": "Read a key from an agent's memory store.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"agent_id": {"type": "string"}, "key": {"type": "string"}},
                    "required": ["agent_id", "key"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "agent_memory_delete",
                "description": "Delete a key from an agent's memory store and record an audit entry.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"agent_id": {"type": "string"}, "key": {"type": "string"}},
                    "required": ["agent_id", "key"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "agent_memory_list",
                "description": "List all memory entries for an agent.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"agent_id": {"type": "string"}},
                    "required": ["agent_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "agent_memory_usage",
                "description": "Return current entry/byte usage and configured limits for an agent.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"agent_id": {"type": "string"}},
                    "required": ["agent_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "agent_memory_audit",
                "description": "Return recent memory write/delete audit entries for an agent.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    },
                    "required": ["agent_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "list_volumes",
                "description": "List named Studio volumes.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "create_volume",
                "description": "Create a named sandboxed volume.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "read_only": {"type": "boolean"},
                        "description": {"type": "string"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "delete_volume",
                "description": "Delete a named volume and its contents.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "volume_list_files",
                "description": "List files inside a volume.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"volume": {"type": "string"}, "prefix": {"type": "string"}},
                    "required": ["volume"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "volume_read_file",
                "description": "Read a file from a volume (utf-8 or base64).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "volume": {"type": "string"},
                        "path": {"type": "string"},
                        "encoding": {"type": "string", "enum": ["utf-8", "base64"]},
                    },
                    "required": ["volume", "path"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "volume_write_file",
                "description": "Write a file into a writable volume (guarded by disk reserve and max size).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "volume": {"type": "string"},
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "encoding": {"type": "string", "enum": ["utf-8", "base64"]},
                    },
                    "required": ["volume", "path", "content"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "volume_delete_file",
                "description": "Delete a file from a writable volume.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"volume": {"type": "string"}, "path": {"type": "string"}},
                    "required": ["volume", "path"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "volume_copy_file",
                "description": "Copy a file between two volumes.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "src_volume": {"type": "string"},
                        "src_path": {"type": "string"},
                        "dst_volume": {"type": "string"},
                        "dst_path": {"type": "string"},
                    },
                    "required": ["src_volume", "src_path", "dst_volume", "dst_path"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
            {
                "name": "get_cancel_status",
                "description": "Inspect cross-worker cancellation status for a run ID.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"run_id": {"type": "string"}},
                    "required": ["run_id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "guardrails_status",
                "description": "Return configured tool compute budgets and disk free-space guard status.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True, "idempotentHint": True},
            },
            {
                "name": "save_agent",
                "description": "Create or update a Studio agent definition.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "instructions": {"type": "string"},
                        "provider": {"type": "string"},
                        "model": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "instructions", "provider"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "save_workflow",
                "description": "Create or update a Studio workflow definition.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "document": {"type": "object"},
                        "steps": {"type": "array"},
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "save_catalog_item",
                "description": "Create or update a Studio catalog resource (prompts, skills, artifacts, toolsets, evaluations, datasets, evaluators, experiments, schedules, connectors, entrypoints, models, externalagents, decisionmodels).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": list(CATALOG_KINDS)},
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "data": {"type": "object"},
                    },
                    "required": ["kind", "name", "data"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": False},
            },
            {
                "name": "archive_catalog_item",
                "description": "Archive a Studio catalog resource.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": list(CATALOG_KINDS)},
                        "id": {"type": "string"},
                        "revision": {"type": "integer"},
                    },
                    "required": ["kind", "id"],
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "idempotentHint": True},
            },
        ]

    def _linked_agents_snapshot(self):
        hub = self.studio.external.link
        items = []
        for record in self.studio.catalog.list("externalagents"):
            if record.get("data", {}).get("transport") != "link":
                continue
            try:
                card = hub.card(record)
                items.append({**card, "connected": bool(card.get("connected"))})
            except ValueError:
                items.append(
                    {
                        "id": record["id"],
                        "name": record.get("name") or record["id"],
                        "transport": "link",
                        "connected": False,
                    }
                )
        return items

    @staticmethod
    def _serialize_grant(grant):
        return {
            "grant_id": grant.grant_id,
            "grantor": grant.grantor,
            "grantee": grant.grantee,
            "scopes": sorted(grant.scopes),
            "expires_at": grant.expires_at.isoformat() if grant.expires_at else None,
            "active": grant.is_active(datetime.now(tz=UTC)),
        }

    def _call_unified_tool(self, name, arguments, *, principal_id, actor, origin=None):
        self._authorize_tool(name, arguments, actor)
        if name == "studio_status":
            linked = self._linked_agents_snapshot()
            return {
                "mode": "team" if self.studio.team else "desktop",
                "run_as_mode": resolve_mode(),
                "trace_id": current_trace_id(),
                "counts": {
                    "agents": len(self.studio.definitions("agents")),
                    "workflows": len(self.studio.definitions("workflows")),
                    "entrypoints": len(self.studio.catalog.list("entrypoints")),
                    "runs": len(self._visible_records("runs", 100, actor)),
                    "linked_agents": len(linked),
                    "linked_agents_connected": sum(1 for item in linked if item.get("connected")),
                },
            }
        if name == "list_catalog":
            kind = arguments["kind"]
            if kind in {"agents", "workflows"}:
                return {"items": self.studio.definitions(kind)}
            items = self.studio.catalog.list(kind, archived=bool(arguments.get("archived")))
            return {"items": self._visible(items, actor) if kind == "artifacts" else items}
        if name == "get_catalog_item":
            kind, item_id = arguments["kind"], arguments["id"]
            if kind in {"agents", "workflows"}:
                return {"id": item_id, "document": self.studio.definition(kind, item_id)}
            record = self.studio.catalog.get(
                kind, item_id, archived=bool(arguments.get("archived"))
            )
            return self._private(record, actor) if kind == "artifacts" else record
        if name == "list_runs":
            limit = int(arguments.get("limit", 25))
            return {"items": self._visible_records("runs", limit, actor)}
        if name == "get_run":
            return self._private(self.studio.run(arguments["run_id"]), actor)
        if name == "start_run":
            target_kind = arguments["target_kind"]
            payload = {"task": arguments["task"]}
            if target_kind == "agent":
                payload["kind"] = "chat"
                payload["agent_id"] = arguments["target_id"]
            else:
                payload["kind"] = "workflow"
                payload["workflow_id"] = arguments["target_id"]
            if arguments.get("provider"):
                payload["provider"] = arguments["provider"]
            if "input" in arguments:
                if target_kind == "workflow":
                    payload["workflow_input"] = arguments["input"]
                else:
                    payload["input"] = arguments["input"]
            if isinstance(actor, dict) and actor.get("nexus_id"):
                payload["requester_nexus_id"] = actor["nexus_id"]
            if isinstance(actor, dict) and actor.get("token_id"):
                payload["_api_token"] = actor["token_id"]
            if target_kind == "agent":
                if arguments.get("session_id"):
                    payload["session_id"] = arguments["session_id"]
                elif arguments.get("context_id"):
                    context_id = _text(arguments["context_id"], "Context ID", 200)
                    owner_id = actor.get("nexus_id") if isinstance(actor, dict) else None
                    record_id = f"direct:agent:{arguments['target_id']}"
                    context_key = hashlib.sha256(
                        (record_id + "\0" + str(owner_id or "") + "\0" + context_id).encode()
                    ).hexdigest()
                    context_path = self.studio._path("a2a-contexts", context_key)
                    if context_path.exists():
                        saved = self.studio._read(context_path)
                        if saved.get("session_id") and self.studio._path(
                            "sessions", saved["session_id"]
                        ).exists():
                            payload["session_id"] = saved["session_id"]
                    run = self.studio.start_run(payload)
                    if run.get("session_id"):
                        self.studio._write(
                            context_path,
                            {
                                "id": context_key,
                                "entrypoint_id": record_id,
                                "owner_id": owner_id,
                                "context_id": context_id,
                                "session_id": run["session_id"],
                            },
                        )
                    return run
            return self.studio.start_run(payload)
        if name == "create_quick_build":
            from nexus.core.quick_build import request_draft

            return request_draft(self.studio, actor, arguments)
        if name == "a2a_list_targets":
            effective_origin = origin or (
                self.studio.team.public_url if self.studio.team else "http://127.0.0.1"
            )
            if arguments.get("target_kind"):
                return self.studio.a2a.directory(
                    arguments["target_kind"], effective_origin, "1.0", actor
                )
            return {
                "items": self.studio.a2a.directory("agent", effective_origin, "1.0", actor)["items"]
                + self.studio.a2a.directory("workflow", effective_origin, "1.0", actor)["items"]
            }
        if name == "a2a_send_message":
            effective_origin = origin or (
                self.studio.team.public_url if self.studio.team else "http://127.0.0.1"
            )
            record = self.studio.a2a.authorize_target(
                arguments["target_kind"], arguments["target_id"], actor, read_only=False
            )
            message = {
                "role": "ROLE_USER",
                "messageId": "mcp-" + _text(arguments["request_id"], "Request ID", 150),
                "parts": [{"text": arguments["task"]}],
            }
            if arguments.get("context_id"):
                message["contextId"] = _text(arguments["context_id"], "Context ID", 200)
            if "input" in arguments:
                message["parts"].append({"data": arguments["input"]})
            blocking = bool(arguments.get("blocking", False))
            result, _ = self.studio.a2a.invoke(
                record,
                "send",
                {"message": message, "configuration": {"returnImmediately": not blocking}},
                "1.0",
                effective_origin,
            )
            return result["task"] if isinstance(result, dict) and "task" in result else result
        if name == "a2a_get_task":
            record = self.studio.a2a.authorize_target(
                arguments["target_kind"], arguments["target_id"], actor, read_only=True
            )
            return self.studio.a2a.task(
                record,
                _text(arguments["task_id"], "Task ID", 96),
                "1.0",
                int(arguments.get("history_length", 0)),
            )
        if name == "cancel_run":
            return self.studio.cancel_run(arguments["run_id"], actor)
        if name in {
            "entrypoint_submit_task",
            "entrypoint_get_task",
            "entrypoint_cancel_task",
            "entrypoint_provide_input",
        }:
            entrypoint_id = arguments["entrypoint_id"]
            # The task runs with the entrypoint owner's identity and credentials.
            record = self._private(self.studio.catalog.get("entrypoints", entrypoint_id), actor)
            inner_name = name.removeprefix("entrypoint_")
            inner_args = {k: v for k, v in arguments.items() if k != "entrypoint_id"}
            inner = self.dispatch(
                record,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": inner_name, "arguments": inner_args},
                },
            )
            if inner.get("isError"):
                raise ValueError(inner["content"][0]["text"])
            return inner["structuredContent"]
        if name == "list_evaluation_reports":
            limit = int(arguments.get("limit", 25))
            return {"items": self._visible_records("evaluation-reports", limit, actor)}
        if name == "get_evaluation_report":
            return self._private(
                self.studio._read(self.studio._path("evaluation-reports", arguments["report_id"])),
                actor,
            )
        if name == "list_linked_agents":
            return {"items": self._linked_agents_snapshot()}
        if name == "list_run_as_grants":
            grants = run_as_authority.grants.list_for(
                grantor=arguments.get("grantor"),
                grantee=arguments.get("grantee"),
            )
            member = self._member(actor)
            if member and member["role"] != "owner":
                grants = [g for g in grants if member["nexus_id"] in {g.grantor, g.grantee}]
            if not arguments.get("include_expired"):
                now = datetime.now(tz=UTC)
                grants = [g for g in grants if g.is_active(now)]
            return {"grants": [self._serialize_grant(g) for g in grants]}
        if name == "create_run_as_grant":
            grantor = str(arguments["grantor"]).strip()
            grantee = str(arguments["grantee"]).strip()
            scopes = [str(s).strip() for s in arguments["scopes"] if isinstance(s, str) and s.strip()]
            if not grantor or not grantee or not scopes or len(scopes) != len(arguments["scopes"]):
                raise ValueError("grantor, grantee, and non-empty scopes are required")
            # Only the account that owns the credentials can lend them out.
            self._assert_grant_party(actor, grantor)
            has_exp = arguments.get("expires_at") is not None
            has_ttl = arguments.get("ttl_seconds") is not None
            if has_exp and has_ttl:
                raise ValueError("provide either expires_at or ttl_seconds, not both")
            expires_at = None
            if has_exp:
                parsed = datetime.fromisoformat(str(arguments["expires_at"]).strip())
                expires_at = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
            elif has_ttl:
                ttl = float(arguments["ttl_seconds"])
                if ttl <= 0:
                    raise ValueError("ttl_seconds must be positive")
                expires_at = datetime.now(tz=UTC) + timedelta(seconds=ttl)
            kwargs = {
                "grantor": grantor,
                "grantee": grantee,
                "scopes": frozenset(scopes),
                "expires_at": expires_at,
            }
            if arguments.get("grant_id"):
                kwargs["grant_id"] = str(arguments["grant_id"]).strip()
                existing = run_as_authority.grants.get(kwargs["grant_id"])
                if existing:
                    self._assert_grant_party(actor, existing.grantor)
            grant = DelegationGrant(**kwargs)
            run_as_authority.grants.add(grant)
            return {"grant": self._serialize_grant(grant)}
        if name == "revoke_run_as_grant":
            grant_id = str(arguments["grant_id"]).strip()
            existing = run_as_authority.grants.get(grant_id)
            if existing:
                self._assert_grant_party(actor, existing.grantor, existing.grantee)
            return {"grant_id": grant_id, "revoked": run_as_authority.grants.revoke(grant_id)}
        if name == "linkedin_auth_status":
            from nexus.connectors.linkedin import linkedin_connector_service

            nexus_id = str(arguments["nexus_id"]).strip()
            ctx = RunAsContext(
                principal_id=str(principal_id or nexus_id),
                acting_for=nexus_id,
                actor_kind="agent",
                scopes=frozenset({"linkedin.auth_status.read"}),
            )
            self._assert_connector_account(ctx, "linkedin", "auth_status.read", actor)
            status = linkedin_connector_service.get_auth_status(nexus_id=nexus_id, run_as=ctx)
            return {
                "nexus_id": status.nexus_id,
                "connected": status.connected,
                "has_access_token": status.has_access_token,
                "has_author_urn": status.has_author_urn,
                "author_urn": status.author_urn,
                "expires_at": status.expires_at.isoformat() if status.expires_at else None,
                "is_expired": status.is_expired,
            }
        if name == "linkedin_publish":
            from nexus.core.social_publish_linkedin import publish_linkedin_text

            nexus_id = arguments.get("nexus_id")
            if self._member(actor):
                nexus_id = str(nexus_id or principal_id)
                self._assert_connector_account(
                    RunAsContext(
                        principal_id=str(principal_id),
                        acting_for=nexus_id,
                        actor_kind="agent",
                        scopes=frozenset({"linkedin.connection.use"}),
                    ),
                    "linkedin",
                    "connection.use",
                    actor,
                )
            return publish_linkedin_text(
                content=arguments["content"],
                campaign_id=arguments["campaign_id"],
                nexus_id=nexus_id,
                dry_run=bool(arguments.get("dry_run", True)),
                idempotency_key=arguments.get("idempotency_key"),
                principal_id=principal_id,
                actor_kind="agent",
            )
        if name == "agent_memory_put":
            return self.studio.agent_memory.put(
                arguments["agent_id"],
                arguments["key"],
                arguments["value"],
                actor=principal_id,
            )
        if name == "agent_memory_get":
            return {
                "entry": self.studio.agent_memory.get(arguments["agent_id"], arguments["key"])
            }
        if name == "agent_memory_delete":
            return {
                "deleted": self.studio.agent_memory.delete(
                    arguments["agent_id"], arguments["key"], actor=principal_id
                )
            }
        if name == "agent_memory_list":
            return {"items": self.studio.agent_memory.list_entries(arguments["agent_id"])}
        if name == "agent_memory_usage":
            return self.studio.agent_memory.usage(arguments["agent_id"])
        if name == "agent_memory_audit":
            return {
                "items": self.studio.agent_memory.audit_log(
                    arguments["agent_id"], limit=int(arguments.get("limit", 50))
                )
            }
        if name == "list_volumes":
            return {"items": self.studio.volumes.list_volumes()}
        if name == "create_volume":
            return self.studio.volumes.create_volume(
                arguments["name"],
                read_only=bool(arguments.get("read_only", False)),
                description=arguments.get("description", ""),
            )
        if name == "delete_volume":
            return {"deleted": self.studio.volumes.delete_volume(arguments["name"])}
        if name == "volume_list_files":
            return {
                "items": self.studio.volumes.list_files(
                    arguments["volume"],
                    prefix=arguments.get("prefix", ""),
                    run_as=RunAsContext.self_service(
                        str(principal_id or "mcp-operator"), ["volume.read"], actor_kind="agent"
                    ),
                )
            }
        if name == "volume_read_file":
            return self.studio.volumes.read_file(
                arguments["volume"],
                arguments["path"],
                encoding=arguments.get("encoding", "utf-8"),
                run_as=RunAsContext.self_service(
                    str(principal_id or "mcp-operator"), ["volume.read"], actor_kind="agent"
                ),
            )
        if name == "volume_write_file":
            return self.studio.volumes.write_file(
                arguments["volume"],
                arguments["path"],
                arguments["content"],
                encoding=arguments.get("encoding", "utf-8"),
                run_as=RunAsContext.self_service(
                    str(principal_id or "mcp-operator"), ["volume.write"], actor_kind="agent"
                ),
            )
        if name == "volume_delete_file":
            return {
                "deleted": self.studio.volumes.delete_file(
                    arguments["volume"],
                    arguments["path"],
                    run_as=RunAsContext.self_service(
                        str(principal_id or "mcp-operator"), ["volume.write"], actor_kind="agent"
                    ),
                )
            }
        if name == "volume_copy_file":
            return self.studio.volumes.copy_file(
                arguments["src_volume"],
                arguments["src_path"],
                arguments["dst_volume"],
                arguments["dst_path"],
                run_as=RunAsContext.self_service(
                    str(principal_id or "mcp-operator"),
                    ["volume.read", "volume.write"],
                    actor_kind="agent",
                ),
            )
        if name == "get_cancel_status":
            if self._member(actor):
                self._private(self.studio.run(arguments["run_id"]), actor)
            return {"cancellation": self.studio.cancel_registry.get(arguments["run_id"])}
        if name == "guardrails_status":
            return self.studio.guardrails.status()
        if name == "save_agent":
            payload = {
                k: arguments[k]
                for k in ("id", "name", "instructions", "provider", "model", "description")
                if k in arguments
            }
            return self.studio.save_definition("agents", payload)
        if name == "save_workflow":
            payload = {
                k: arguments[k]
                for k in ("id", "name", "description", "document", "steps")
                if k in arguments
            }
            return self.studio.save_definition("workflows", payload)
        if name == "save_catalog_item":
            payload = {
                k: arguments[k]
                for k in ("id", "name", "description", "data")
                if k in arguments
            }
            kind, member = arguments["kind"], self._member(actor)
            if member:
                payload["requester_nexus_id"] = member["nexus_id"]
                if (
                    kind == "artifacts"
                    and payload.get("id")
                    and self.studio.catalog._path(kind, payload["id"]).exists()
                ):
                    self._private(self.studio.catalog.get(kind, payload["id"], archived=True), actor)
            return self.studio.catalog.save(kind, payload)
        if name == "archive_catalog_item":
            if arguments["kind"] == "artifacts":
                self._private(
                    self.studio.catalog.get("artifacts", arguments["id"], archived=True), actor
                )
            revision = arguments.get("revision")
            if revision is None:
                revision = self.studio.catalog.get(
                    arguments["kind"], arguments["id"], archived=True
                )["revision"]
            return self.studio.catalog.archive(
                arguments["kind"], arguments["id"], {"revision": revision, "archived": True}
            )
        raise A2AError(-32602, "Tool not found")

    def _list_resources(self, actor=None):
        from nexus.core.studio_team import ROLES

        member = self._member(actor)
        resources = []
        for art in self._visible(self.studio.catalog.list("artifacts"), actor):
            resources.append(
                {
                    "uri": f"studio://artifacts/{art['id']}",
                    "name": art.get("name") or art["id"],
                    "description": art.get("description") or "",
                    "mimeType": "text/plain",
                }
            )
        volume_role = UNIFIED_TOOL_ROLES["volume_list_files"]
        may_read_volumes = not member or ROLES[member["role"]] >= ROLES[volume_role]
        for vol in self.studio.volumes.list_volumes() if may_read_volumes else ():
            for item in self.studio.volumes.list_files(vol["name"]):
                resources.append(
                    {
                        "uri": f"studio://volumes/{vol['name']}/{item['path']}",
                        "name": f"{vol['name']}/{item['path']}",
                        "mimeType": "application/octet-stream",
                    }
                )
        return {"resources": resources}

    def _read_resource(self, uri, *, principal_id, actor=None):
        uri = str(uri or "").strip()
        if uri.startswith("studio://artifacts/"):
            artifact_id = uri.removeprefix("studio://artifacts/").strip()
            art = self._private(self.studio.catalog.get("artifacts", artifact_id), actor)
            data = art.get("data") or {}
            if "content_base64" in data or ("store_id" in data and "blob_key" in data):
                raw = self.studio.artifacts.get(art)
                try:
                    return {
                        "contents": [
                            {"uri": uri, "mimeType": "text/plain", "text": raw.decode("utf-8")}
                        ]
                    }
                except UnicodeDecodeError:
                    return {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/octet-stream",
                                "blob": base64.b64encode(raw).decode("ascii"),
                            }
                        ]
                    }
            text = data.get("content")
            if not isinstance(text, str):
                text = json.dumps(data, ensure_ascii=False)
            return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": text}]}
        if uri.startswith("studio://volumes/"):
            rest = uri.removeprefix("studio://volumes/")
            if "/" not in rest:
                raise A2AError(-32602, "Volume resource URI must include volume and path")
            self._require_role(actor, UNIFIED_TOOL_ROLES["volume_read_file"], "Reading volumes")
            vol_name, rel_path = rest.split("/", 1)
            ctx = RunAsContext.self_service(
                str(principal_id or "mcp-operator"), ["volume.read"], actor_kind="agent"
            )
            try:
                loaded = self.studio.volumes.read_file(
                    vol_name, rel_path, encoding="utf-8", run_as=ctx
                )
                return {
                    "contents": [
                        {"uri": uri, "mimeType": "text/plain", "text": loaded["content"]}
                    ]
                }
            except UnicodeDecodeError:
                loaded = self.studio.volumes.read_file(
                    vol_name, rel_path, encoding="base64", run_as=ctx
                )
                return {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/octet-stream",
                            "blob": loaded["content"],
                        }
                    ]
                }
        raise A2AError(-32602, "Unknown resource URI")

    def _list_prompts(self):
        return {
            "prompts": [
                {
                    "name": p["id"],
                    "title": p.get("name") or p["id"],
                    "description": p.get("description") or "",
                    "arguments": [
                        {"name": key, "required": False}
                        for key in sorted((p.get("data") or {}).get("variables") or {})
                    ],
                }
                for p in self.studio.catalog.list("prompts")
            ]
        }

    def _get_prompt(self, name, arguments):
        prompt_name = str(name or "").strip()
        if not prompt_name:
            raise A2AError(-32602, "Prompt name is required")
        try:
            rec = self.studio.catalog.get("prompts", prompt_name)
        except (FileNotFoundError, ValueError):
            rec = next(
                (p for p in self.studio.catalog.list("prompts") if p.get("name") == prompt_name),
                None,
            )
            if rec is None:
                raise A2AError(-32602, "Prompt not found") from None
        data = rec.get("data") or {}
        text = data.get("content") or data.get("template") or data.get("prompt")
        if not isinstance(text, str):
            text = json.dumps(data, ensure_ascii=False)
        if isinstance(arguments, dict):
            for key, value in arguments.items():
                val_str = str(value)
                text = re.sub(r"\{\{\s*" + re.escape(str(key)) + r"\s*\}\}", val_str, text)
                text = text.replace("{" + str(key) + "}", val_str)
        return {
            "description": rec.get("description") or "",
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        }

    def dispatch_unified(self, request, *, principal_id="mcp-operator", actor=None, origin=None):
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
        ):
            raise A2AError(-32600, "Expected a JSON-RPC object")
        method, params = request["method"], request.get("params", {})
        if not isinstance(params, dict):
            raise A2AError(-32602, "Parameters must be an object")
        if method.startswith("notifications/") and "id" not in request:
            return None
        if type(request.get("id")) not in {str, int}:
            raise A2AError(-32600, "Request ID must be a string or integer")
        if actor and actor.get("ghabs_profile"):
            from nexus.core.studio_ghabs import Management

            if method == "initialize":
                return {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "studio-ghabs", "version": "1.0.0"},
                }
            if method == "ping":
                return {}
            return Management(self.studio, actor).dispatch(method, params)
        if method == "initialize":
            return {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "nexus-arc-studio", "version": "1.0.0"},
                "instructions": "Unified Nexus ARC / Studio MCP server. Covers catalog, authoring, runs, entrypoints, evaluations, Agent Link, run-as grants, connectors, memory, volumes, guardrails, resources, and prompts.",
            }
        if method == "ping":
            return {}
        if method == "resources/list":
            return self._list_resources(actor)
        if method == "resources/read":
            try:
                return self._read_resource(
                    params.get("uri"), principal_id=principal_id, actor=actor
                )
            except PermissionError as exc:
                raise A2AError(-32003, str(exc)) from None
            except FileNotFoundError:
                raise A2AError(-32002, "Resource not found") from None
        if method == "prompts/list":
            return self._list_prompts()
        if method == "prompts/get":
            return self._get_prompt(params.get("name"), params.get("arguments"))
        if method == "tools/list":
            return {"tools": self.unified_tools()}
        if method != "tools/call":
            raise A2AError(-32601, "Method not supported")
        name, arguments = params.get("name"), params.get("arguments", {})
        spec = next((tool for tool in self.unified_tools() if tool["name"] == name), None)
        if spec is None:
            raise A2AError(-32602, "Tool not found")
        from nexus.core.studio_openapi import _validate

        try:
            _validate({}, spec["inputSchema"], arguments)
            result = self._call_unified_tool(
                name, arguments, principal_id=principal_id, actor=actor, origin=origin
            )
            trace_id = current_trace_id()
            if trace_id and isinstance(result, dict) and "trace_id" not in result:
                result = {**result, "trace_id": trace_id}
            return {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                "structuredContent": result,
                "isError": False,
            }
        except (ValueError, PermissionError, FileNotFoundError, KeyError) as exc:
            return {
                "content": [{"type": "text", "text": str(exc) or "Tool action failed"}],
                "isError": True,
            }
