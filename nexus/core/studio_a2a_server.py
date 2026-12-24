"""Opt-in A2A gateway for explicitly exposed bearer entrypoints.

Bearer callers run as the entrypoint creator. They cannot approve paused gates.
Task mappings and message deduplication share Studio's transactional state.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time

from nexus.core.studio_a2a_content import OUTPUT_MODES, artifacts, validate_modes
from nexus.core.studio_catalog import _text

BUILTIN_AGENTS = {
    "general-assistant": {
        "name": "General assistant",
        "description": (
            "Direct conversation with your selected provider and tools. "
            "Flexible general-purpose assistant for any task."
        ),
        "tags": ["text", "built-in", "chat"],
    },
    "studio-assistant": {
        "name": "Studio assistant",
        "description": (
            "Answers platform questions and reads, lists and proposes edits to "
            "workspace files. Every change waits for your Apply and is versioned in git."
        ),
        "tags": ["text", "built-in", "help", "workspace"],
    },
}


class A2AError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class StudioA2AServer:
    def __init__(self, studio):
        self.studio = studio
        self.grpc_servers = {}
        from nexus.core.studio_a2a_push import StudioA2APush

        self.push = StudioA2APush(studio)

    def authorize(self, identity, bearer):
        record = self.studio.catalog.get("entrypoints", identity)
        if not record["data"].get("a2a_enabled") or not self.studio.operations.authorize_entrypoint(
            identity, bearer
        ):
            raise PermissionError("A2A entrypoint authorization required")
        if self.studio.team:
            self.studio.team.assert_execution(record.get("owner_id"))
        return record

    def _assert_direct_actor(self, actor, *, read_only=False):
        if not self.studio.team:
            return None
        from nexus.core.studio_team import ROLES

        if not isinstance(actor, dict):
            raise PermissionError("A2A authorization required")
        nexus_id = actor.get("nexus_id")
        role = actor.get("role")
        if not nexus_id or role not in ROLES or nexus_id not in self.studio.team.bindings:
            raise PermissionError("A2A authorization required")
        try:
            allowed = self.studio.team.manager.has_project_access(
                nexus_id, self.studio.team.project_key
            )
        except Exception:
            allowed = False
        if not allowed:
            raise PermissionError("A2A authorization required")
        if not read_only:
            if ROLES[role] < ROLES["operator"]:
                raise PermissionError("Execution access is required for A2A tasks")
            self.studio.team.assert_execution(nexus_id)
        return actor

    def _direct_record(self, target_kind, target_id, doc, actor=None):
        collection = "agents" if target_kind == "agent" else "workflows"
        meta = doc.get("metadata") or {}
        return {
            "id": f"direct:{target_kind}:{target_id}",
            "name": meta.get("name") or target_id,
            "description": meta.get("description")
            or (doc.get("spec", {}).get("purpose", "") if target_kind == "agent" else ""),
            "owner_id": actor["nexus_id"] if actor else None,
            "api_token_id": actor.get("token_id") if actor else None,
            "direct": True,
            "route_prefix": f"/api/a2a/{collection}/{target_id}",
            "data": {
                "target_kind": target_kind,
                "target_id": target_id,
                "enabled": True,
                "a2a_enabled": True,
                "a2a_push_enabled": False,
            },
        }

    def builtin_exposed(self, agent_id):
        if agent_id not in BUILTIN_AGENTS:
            return False
        path = self.studio._path("builtin-agents", agent_id)
        if not path.exists():
            return False
        return bool(self.studio._read(path).get("a2a_exposed"))

    def builtin_agents(self):
        return [
            {
                "id": aid,
                "name": meta["name"],
                "description": meta["description"],
                "a2a_exposed": self.builtin_exposed(aid),
            }
            for aid, meta in BUILTIN_AGENTS.items()
        ]

    def set_builtin_a2a(self, agent_id, exposed, actor=None):
        if agent_id not in BUILTIN_AGENTS:
            raise FileNotFoundError("Built-in agent not found")
        if type(exposed) is not bool:
            raise ValueError("a2a_exposed must be true or false")
        meta = BUILTIN_AGENTS[agent_id]
        with self.studio.lock:
            self.studio._write(
                self.studio._path("builtin-agents", agent_id),
                {
                    "id": agent_id,
                    "a2a_exposed": exposed,
                    "updated_by": actor.get("nexus_id") if isinstance(actor, dict) else None,
                    "updated_at": time.time(),
                },
            )
        return {
            "id": agent_id,
            "name": meta["name"],
            "description": meta["description"],
            "a2a_exposed": exposed,
        }

    def _builtin_record(self, agent_id, actor=None):
        meta = BUILTIN_AGENTS[agent_id]
        return {
            "id": f"direct:agent:{agent_id}",
            "name": meta["name"],
            "description": meta["description"],
            "owner_id": actor["nexus_id"] if actor else None,
            "api_token_id": actor.get("token_id") if actor else None,
            "direct": True,
            "builtin": True,
            "route_prefix": f"/api/a2a/agents/{agent_id}",
            "data": {
                "target_kind": "agent",
                "target_id": agent_id,
                "builtin": True,
                "enabled": True,
                "a2a_enabled": True,
                "a2a_push_enabled": False,
            },
        }

    def authorize_target(self, target_kind, target_id, actor=None, *, read_only=False):
        if target_kind not in {"agent", "workflow"}:
            raise ValueError("Unsupported A2A target kind")
        from nexus.core.studio import _identity

        target_id = _identity(target_id)
        self._assert_direct_actor(actor, read_only=read_only)
        if target_kind == "agent" and target_id in BUILTIN_AGENTS:
            if not self.builtin_exposed(target_id):
                raise PermissionError("Agent is not exposed via A2A")
            return self._builtin_record(target_id, actor)
        collection = "agents" if target_kind == "agent" else "workflows"
        doc = self.studio.definition(collection, target_id)
        exposed = (
            doc.get("spec", {}).get("a2a_exposed") is True
            if target_kind == "agent"
            else doc.get("metadata", {}).get("a2a_exposed") is True
        )
        if not exposed:
            raise PermissionError(f"{target_kind.title()} is not exposed via A2A")
        return self._direct_record(target_kind, target_id, doc, actor)

    def directory(self, target_kind, origin, version, actor=None):
        if target_kind not in {"agent", "workflow"}:
            raise ValueError("Unsupported A2A target kind")
        self._assert_direct_actor(actor, read_only=True)
        collection = "agents" if target_kind == "agent" else "workflows"
        items = []
        if target_kind == "agent":
            for agent_id in BUILTIN_AGENTS:
                if not self.builtin_exposed(agent_id):
                    continue
                record = self._builtin_record(agent_id, actor)
                items.append(
                    {
                        "id": agent_id,
                        "kind": "agent",
                        "builtin": True,
                        "name": record["name"],
                        "description": record["description"],
                        "card_url": origin + record["route_prefix"] + "/agent-card.json",
                        "endpoint_url": origin + record["route_prefix"],
                        "rest_url": origin + record["route_prefix"] + "/rest",
                        "card": self.card(record, origin, version),
                    }
                )
        for entry in self.studio.definitions(collection):
            if "error" in entry:
                continue
            doc = entry.get("document") or {}
            exposed = (
                doc.get("spec", {}).get("a2a_exposed") is True
                if target_kind == "agent"
                else doc.get("metadata", {}).get("a2a_exposed") is True
            )
            if not exposed:
                continue
            record = self._direct_record(target_kind, entry["id"], doc, actor)
            items.append(
                {
                    "id": entry["id"],
                    "kind": target_kind,
                    "name": record["name"],
                    "description": record["description"],
                    "card_url": origin + record["route_prefix"] + "/agent-card.json",
                    "endpoint_url": origin + record["route_prefix"],
                    "rest_url": origin + record["route_prefix"] + "/rest",
                    "card": self.card(record, origin, version),
                }
            )
        return {"items": items}

    def card(self, record, origin, version):
        endpoint = origin + record.get("route_prefix", "/api/a2a/" + record["id"])
        is_direct_workflow = record.get("direct") and record["data"]["target_kind"] == "workflow"
        default_desc = (
            "Nexus Studio workflow" if is_direct_workflow else "Nexus Studio text agent"
        )
        skill_tags = ["workflow"] if is_direct_workflow else ["text"]
        common = {
            "name": record["name"],
            "description": record["description"] or default_desc,
            "version": "1.0.0",
            "defaultInputModes": [
                "text/plain",
                "application/json",
                "application/pdf",
            ],
            "defaultOutputModes": list(OUTPUT_MODES),
            "capabilities": {"streaming": True, "pushNotifications": self.push.enabled(record)},
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "security": [{"bearer": []}],
            "skills": [
                {
                    "id": record["data"]["target_id"],
                    "name": record["name"],
                    "description": "Runs the configured target. Workflow approvals require the Nexus interface.",
                    "tags": skill_tags,
                }
            ],
        }
        if record.get("builtin"):
            meta = BUILTIN_AGENTS[record["data"]["target_id"]]
            common["skills"] = [
                {
                    "id": record["data"]["target_id"],
                    "name": meta["name"],
                    "description": meta["description"],
                    "tags": list(meta["tags"]),
                }
            ]
        elif record["data"]["target_kind"] == "agent":
            from nexus.core.studio_agent_settings import validate_settings

            target = self.studio.definition("agents", record["data"]["target_id"])
            metadata = target.get("spec", {}).get("agent_card")
            if metadata:
                metadata = validate_settings(self.studio, {"agent_card": metadata})["agent_card"]
                # Routing descriptions cannot add protocol, auth or execution capabilities.
                for field in ("description", "version", "documentationUrl", "provider"):
                    if field in metadata:
                        common[field] = metadata[field]
                if metadata.get("skills"):
                    common["skills"] = metadata["skills"]
        if version == "0.3":
            return {
                **common,
                "protocolVersion": "0.3.0",
                "url": endpoint,
                "preferredTransport": "JSONRPC",
            }
        common.pop("security")
        common["securitySchemes"] = {"bearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}}
        common["securityRequirements"] = [{"schemes": {"bearer": {"list": []}}}]
        common["capabilities"]["extendedAgentCard"] = True
        interfaces = [
            {"url": endpoint, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"},
            {"url": endpoint + "/rest", "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"},
        ]
        grpc_server = self.grpc_servers.get(record["id"])
        if grpc_server:
            interfaces.append(grpc_server.interface)
        return {**common, "supportedInterfaces": interfaces}

    @staticmethod
    def version(value):
        version = value or "0.3"
        if version not in {"0.3", "1.0"}:
            raise A2AError(-32009, "Supported A2A versions: 1.0 and 0.3")
        return version

    def task(self, entrypoint, identity, version, history_length=0):
        try:
            mapping = self.studio._read(self.studio._path("a2a-tasks", identity))
            if mapping["entrypoint_id"] != entrypoint["id"] or mapping.get(
                "owner_id"
            ) != entrypoint.get("owner_id"):
                raise FileNotFoundError
            run = self.studio.run(identity)
            run_owner = run["owner_id"] if "owner_id" in run else run.get("requester_nexus_id")
            if run_owner != entrypoint.get("owner_id"):
                raise FileNotFoundError
        except FileNotFoundError:
            raise A2AError(-32001, "Task not found") from None
        state = {
            "queued": "submitted",
            "running": "working",
            "waiting": "input-required",
            "completed": "completed",
            "cancelled": "canceled",
        }.get(run["status"], "failed")
        result = {
            "id": identity,
            "contextId": mapping["context_id"],
            "status": {
                "state": "TASK_STATE_" + state.upper().replace("-", "_")
                if version == "1.0"
                else state,
                "timestamp": run.get("updated_at", run["created_at"]),
            },
        }
        if version == "0.3":
            result["kind"] = "task"
        output = artifacts(self.studio, run, entrypoint, version)
        if output:
            result["artifacts"] = output
        if run.get("error") or run["status"] == "waiting":
            result["status"]["message"] = {
                "messageId": identity + "-status",
                "role": "ROLE_AGENT" if version == "1.0" else "agent",
                "parts": [
                    {
                        "text": run.get("error") or "Approval required in the Nexus interface",
                        **({"kind": "text"} if version == "0.3" else {}),
                    }
                ],
                **({"kind": "message"} if version == "0.3" else {}),
            }
        if history_length:
            session_id = mapping.get("session_id")
            if session_id and self.studio._path("sessions", session_id).exists():
                session = self.studio.session(session_id)
                msgs = [m for m in session.get("messages", []) if m.get("status") != "failed"]
                sliced = msgs[-history_length:]
                offset = len(msgs) - len(sliced)
                history = []
                for idx, msg in enumerate(sliced, start=offset):
                    is_user = msg.get("role") == "user"
                    role = (
                        ("ROLE_USER" if version == "1.0" else "user")
                        if is_user
                        else ("ROLE_AGENT" if version == "1.0" else "agent")
                    )
                    msg_id = (
                        mapping["message_id"]
                        if is_user and msg.get("content") == run["task"] and idx >= len(msgs) - 2
                        else f"{session_id}-{idx}"
                    )
                    history.append(
                        {
                            "messageId": msg_id,
                            "role": role,
                            "parts": [
                                {
                                    "text": str(msg.get("content") or ""),
                                    **({"kind": "text"} if version == "0.3" else {}),
                                }
                            ],
                            **({"kind": "message"} if version == "0.3" else {}),
                        }
                    )
                result["history"] = history
            else:
                result["history"] = [
                    {
                        "messageId": mapping["message_id"],
                        "role": "ROLE_USER" if version == "1.0" else "user",
                        "parts": [
                            {"text": run["task"], **({"kind": "text"} if version == "0.3" else {})}
                        ],
                        **({"kind": "message"} if version == "0.3" else {}),
                    }
                ]
        return result

    @staticmethod
    def stopped(task):
        return str(task["status"]["state"]).lower().removeprefix("task_state_") not in {
            "working",
            "submitted",
        }

    def send(self, record, params, version):
        message = params.get("message")
        if not isinstance(message, dict) or message.get("role") != (
            "ROLE_USER" if version == "1.0" else "user"
        ):
            raise A2AError(-32602, "A user message is required")
        parts = message.get("parts")
        if (
            not isinstance(parts, list)
            or not 1 <= len(parts) <= 10
            or any(not isinstance(p, dict) for p in parts)
        ):
            raise A2AError(-32602, "Supply between one and ten message parts")
        texts, structured, files = [], [], []
        for part in parts:
            if sum(key in part for key in ("text", "data", "file", "raw", "url")) != 1:
                raise A2AError(-32602, "Each message part must have one content type")
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif "data" in part and (version == "1.0" or isinstance(part["data"], (dict, list))):
                structured.append(part["data"])
            elif isinstance(part.get("file"), dict) and version == "0.3":
                file = part["file"]
                if not isinstance(file.get("bytes"), str) or file.get("uri"):
                    raise A2AError(
                        -32005, "Use inline file bytes; remote file URLs are not fetched"
                    )
                files.append((file.get("name", "attachment.bin"), file["bytes"]))
            elif isinstance(part.get("raw"), str) and version == "1.0":
                files.append((part.get("filename", "attachment.bin"), part["raw"]))
            else:
                raise A2AError(-32005, "Unsupported message part")
        try:
            structured_size = len(json.dumps(structured, allow_nan=False).encode())
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise A2AError(-32602, "Structured input must contain finite JSON values") from None
        if len(files) > 5 or structured_size > 64000:
            raise A2AError(-32602, "Use up to five files and 64 KiB of structured data")
        # Validate every attachment before creating any records or queuing work.
        total = 0
        for filename, encoded in files:
            if (
                not isinstance(filename, str)
                or not 1 <= len(filename) <= 200
                or filename in {".", ".."}
                or any(char in filename for char in ("/", "\\"))
                or any(ord(char) < 32 for char in filename)
                or len(encoded) > 4 * ((16 * 1024 * 1024 + 2) // 3)
            ):
                raise A2AError(-32602, "Invalid inline filename or file exceeds 16 MiB")
            try:
                content = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise A2AError(-32602, "Invalid inline file encoding") from None
            total += len(content)
            if len(content) > 16 * 1024 * 1024 or total > 32 * 1024 * 1024:
                raise A2AError(-32602, "Inline files exceed 16 MiB each or 32 MiB combined")
        text = _text(
            "\n".join(texts)
            or (json.dumps(structured[0]) if structured else "Analyze the supplied files"),
            "Message text",
            16000,
        )
        message_id = _text(message.get("messageId"), "Message ID", 200)
        context_id = _text(message.get("contextId") or message_id, "Context ID", 200)
        digest = hashlib.sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()
        key = hashlib.sha256((record["id"] + "\0" + message_id).encode()).hexdigest()
        with self.studio.lock:
            path = self.studio._path("a2a-messages", key)
            if path.exists():
                saved = self.studio._read(path)
                if saved["digest"] != digest:
                    raise A2AError(-32602, "Message ID already used with different content")
                self.task(record, saved["run_id"], version)
                return saved["run_id"]
            continuation_id = message.get("taskId")
            if continuation_id:
                previous = self.task(record, continuation_id, version)
                if message.get("contextId") and message["contextId"] != previous["contextId"]:
                    raise A2AError(-32602, "Continuation context must match its task")
                run = self.studio.run(continuation_id)
                pending = run.get("awaiting_input", [])
                if run["status"] != "waiting" or not pending or files:
                    raise A2AError(
                        -32004,
                        "Task does not accept this continuation; approval gates require Nexus UI",
                    )
                value = structured[0] if structured else text
                if isinstance(value, dict) and set(value) == {"_mcp_scalar"}:
                    value = value["_mcp_scalar"]
                values = {pending[0]["id"]: value} if len(pending) == 1 else value
                run = self.studio.graph.structured.resume_input(continuation_id, values)
                self.studio._write(path, {"id": key, "run_id": run["id"], "digest": digest})
                return run["id"]
            artifact_ids = []
            for index, (filename, encoded) in enumerate(files):
                artifact_id = "a2a-" + key[:48] + "-" + str(index)
                artifact_path = self.studio.catalog._path("artifacts", artifact_id)
                if not artifact_path.exists():
                    self.studio.catalog.save(
                        "artifacts",
                        {
                            "id": artifact_id,
                            "name": str(filename)[:200],
                            "requester_nexus_id": record.get("owner_id"),
                            "data": {"filename": filename, "content_base64": encoded},
                        },
                    )
                artifact_ids.append(artifact_id)
            is_agent = record["data"]["target_kind"] == "agent"
            context_key = hashlib.sha256(
                (record["id"] + "\0" + str(record.get("owner_id") or "") + "\0" + context_id).encode()
            ).hexdigest()
            context_path = self.studio._path("a2a-contexts", context_key)
            request = {"task": text, "workflow_input": text, "artifact_ids": artifact_ids}
            if structured:
                request["workflow_input"] = structured[0] if len(structured) == 1 else structured
            if is_agent and context_path.exists():
                saved_ctx = self.studio._read(context_path)
                if saved_ctx.get("session_id") and self.studio._path(
                    "sessions", saved_ctx["session_id"]
                ).exists():
                    request["session_id"] = saved_ctx["session_id"]
            try:
                if record.get("direct"):
                    launch_ctx = {"artifact_ids": artifact_ids}
                    if not is_agent:
                        launch_ctx["workflow_input"] = request["workflow_input"]
                    if "session_id" in request:
                        launch_ctx["session_id"] = request["session_id"]
                    if record.get("api_token_id"):
                        launch_ctx["_api_token"] = record["api_token_id"]
                    run = self.studio.operations.launch_target(
                        record["data"], text, record.get("owner_id"), launch_ctx
                    )
                else:
                    run = self.studio.operations.trigger_entrypoint(record["id"], request)
            except ValueError as exc:
                msg = str(exc)
                if "already has a running task" in msg or "archived" in msg:
                    raise A2AError(-32004, msg) from exc
                raise
            if is_agent and run.get("session_id"):
                self.studio._write(
                    context_path,
                    {
                        "id": context_key,
                        "entrypoint_id": record["id"],
                        "owner_id": record.get("owner_id"),
                        "context_id": context_id,
                        "session_id": run["session_id"],
                    },
                )
            self.studio._write(
                self.studio._path("a2a-tasks", run["id"]),
                {
                    "id": run["id"],
                    "entrypoint_id": record["id"],
                    "owner_id": record.get("owner_id"),
                    "context_id": context_id,
                    "message_id": message_id,
                    "session_id": run.get("session_id"),
                },
            )
            self.studio._write(path, {"id": key, "run_id": run["id"], "digest": digest})
            return run["id"]

    def dispatch(self, record, request, version, origin):
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or type(request.get("id")) not in {str, int}
        ):
            raise A2AError(-32600, "Expected a JSON-RPC request with an ID")
        method, params = request.get("method"), request.get("params", {})
        if not isinstance(params, dict):
            raise A2AError(-32602, "Parameters must be an object")
        methods = (
            {
                "SendMessage": "send",
                "SendStreamingMessage": "stream",
                "GetTask": "get",
                "SubscribeToTask": "subscribe",
                "CancelTask": "cancel",
                "ListTasks": "list",
                "GetExtendedAgentCard": "card",
                "CreateTaskPushNotificationConfig": "push-create",
                "GetTaskPushNotificationConfig": "push-get",
                "ListTaskPushNotificationConfigs": "push-list",
                "DeleteTaskPushNotificationConfig": "push-delete",
            }
            if version == "1.0"
            else {
                "message/send": "send",
                "message/stream": "stream",
                "tasks/get": "get",
                "tasks/resubscribe": "subscribe",
                "tasks/cancel": "cancel",
                "agent/getAuthenticatedExtendedCard": "card",
                "tasks/pushNotificationConfig/set": "push-create",
                "tasks/pushNotificationConfig/get": "push-get",
                "tasks/pushNotificationConfig/list": "push-list",
                "tasks/pushNotificationConfig/delete": "push-delete",
            }
        )
        operation = methods.get(method)
        if operation is None:
            if "PushNotification" in str(method) or "pushNotification" in str(method):
                raise A2AError(-32003, "Push notifications are not offered; use task subscriptions")
            raise A2AError(-32601, "Method not found")
        return self.invoke(record, operation, params, version, origin)

    def invoke(self, record, operation, params, version, origin, *, wait_active=None):
        """One task service for JSON-RPC, REST and the MCP gateway."""
        if not isinstance(params, dict):
            raise A2AError(-32602, "Parameters must be an object")
        if operation.startswith("push-"):
            return self.push.invoke(record, operation, params, version), False
        history = params.get("historyLength", 0)
        if type(history) is not int or not 0 <= history <= 100:
            raise A2AError(-32602, "History length must be between 0 and 100")
        if operation == "card":
            return self.card(record, origin, version), False
        if operation == "list":
            size = params.get("pageSize", 50)
            if type(size) is not int or not 1 <= size <= 100:
                raise A2AError(-32602, "Page size must be between 1 and 100")
            try:
                offset = int(params.get("pageToken") or "0")
                if not 0 <= offset <= 1000000:
                    raise ValueError
            except (ValueError, TypeError):
                raise A2AError(-32602, "Invalid page token") from None
            tasks = [
                self.task(record, row["id"], version)
                for row in self.studio.records("a2a-tasks", limit=None)
                if row["entrypoint_id"] == record["id"]
                and row.get("owner_id") == record.get("owner_id")
            ]
            tasks = [
                task
                for task in tasks
                if (not params.get("contextId") or task["contextId"] == params["contextId"])
                and (not params.get("status") or task["status"]["state"] == params["status"])
            ]
            return {
                "tasks": tasks[offset : offset + size],
                "nextPageToken": str(offset + size) if offset + size < len(tasks) else "",
                "totalSize": len(tasks),
            }, False
        if operation in {"send", "stream"}:
            config = params.get("configuration", {})
            if not isinstance(config, dict):
                raise A2AError(-32602, "Configuration must be an object")
            flag = "returnImmediately" if version == "1.0" else "blocking"
            if flag in config and type(config[flag]) is not bool:
                raise A2AError(-32602, "Execution mode must be a boolean")
            validate_modes(config)
            push_field = (
                "taskPushNotificationConfig" if version == "1.0" else "pushNotificationConfig"
            )
            wrong_field = (
                "pushNotificationConfig" if version == "1.0" else "taskPushNotificationConfig"
            )
            if wrong_field in config:
                raise A2AError(
                    -32003, "Use the push configuration field for the selected A2A version"
                )
            push_config = (
                self.push.validate(record, config[push_field], version, sending=True)
                if push_field in config
                else None
            )
            # Queue task and callback registration in the same SQL transaction.
            with self.studio.lock:
                identity = self.send(record, params, version)
                if push_config:
                    push_config["id"] = (
                        config[push_field].get("id")
                        or "message-"
                        + hashlib.sha256(params["message"]["messageId"].encode()).hexdigest()[:48]
                    )
                    self.push.create(record, identity, push_config, version)
        else:
            identity = _text(params.get("id"), "Task ID", 96)
        task = self.task(record, identity, version, history)
        if operation == "cancel":
            actor = (
                {
                    "nexus_id": record["owner_id"],
                    "role": self.studio.team.bindings[record["owner_id"]],
                }
                if self.studio.team
                else None
            )
            try:
                self.studio.cancel_run(identity, actor)
            except ValueError as exc:
                raise A2AError(-32002, str(exc)) from exc
            task = self.task(record, identity, version)
        if operation == "subscribe" and self.stopped(task):
            raise A2AError(-32004, "Task is already terminal or paused; use GetTask")
        if operation == "send" and (
            config.get("returnImmediately") is not True
            if version == "1.0"
            else config.get("blocking") is True
        ):
            deadline = time.monotonic() + 300
            while not self.stopped(task) and not self.studio.closing:
                if wait_active is not None and not wait_active():
                    raise A2AError(-32004, "Request closed; retrieve the existing task by ID")
                if time.monotonic() > deadline:
                    raise A2AError(
                        -32000, "Wait timed out. Repeat the same message ID to retrieve its task"
                    )
                time.sleep(0.25)
                task = self.task(record, identity, version, history)
        return (
            {"task": task} if version == "1.0" and operation == "send" else task
        ), operation in {"stream", "subscribe"}

    def updates(self, record, task, version, bearer, *, active=None, reauthorize=None):
        identity, previous = task["id"], None
        deadline = time.monotonic() + 30
        while (
            not self.studio.closing and time.monotonic() < deadline and (active is None or active())
        ):
            if reauthorize is not None:
                reauthorize()
            else:
                self.authorize(record["id"], bearer)
            current = self.task(record, identity, version)
            if previous is None:
                yield {"task": current} if version == "1.0" else current
            elif current != previous:
                if current.get("artifacts") != previous.get("artifacts"):
                    for artifact in current.get("artifacts", []):
                        update = {
                            "taskId": identity,
                            "contextId": current["contextId"],
                            "artifact": artifact,
                            "append": False,
                            "lastChunk": self.stopped(current),
                        }
                        yield (
                            {"artifactUpdate": update}
                            if version == "1.0"
                            else {"kind": "artifact-update", **update}
                        )
                update = {
                    "taskId": identity,
                    "contextId": current["contextId"],
                    "status": current["status"],
                }
                yield (
                    {"statusUpdate": update}
                    if version == "1.0"
                    else {"kind": "status-update", "final": self.stopped(current), **update}
                )
            if self.stopped(current):
                return
            previous = current
            time.sleep(0.25)
