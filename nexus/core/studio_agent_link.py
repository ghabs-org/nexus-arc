"""Agent link: a registered agent dials Studio over one WebSocket and runs external-agent tasks.

The agent opens ``GET /api/link/v1/connect`` with a bearer link token and its registered
name, describes itself, then consumes tasks. Studio sends each task, records the agent's
reported model and tool steps as content-free execution events and token usage, and
publishes its final answer through the external-agent result path.

Prompts (approvals and questions) wait as run inputs. Peer calls run the workspace
agents and other linked agents (``linked:<name>``) a linked agent's record allows,
inside its run.

A linked agent's own run is saved under ``link-tasks`` with its held answers and open
prompts. After a Studio restart it is delivered again, so an agent that kept running
through the restart reattaches and one that restarted runs it again. Workflow-node and
peer tasks, and SQL-state deployments, are not saved: a restart interrupts them. Cards
live in this process; agents describe themselves again when they reconnect.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

PROTOCOL = "nexus-agent-link.v1"
AGENT_HEADER = "Nexus-Agent"
# Extra subprotocol and agent-header names this host also accepts, comma separated.
COMPAT_PROTOCOLS_ENV = "NEXUS_AGENT_LINK_COMPAT_PROTOCOLS"
COMPAT_HEADERS_ENV = "NEXUS_AGENT_LINK_COMPAT_HEADERS"
FRAME_VERSION = 2
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_INFLIGHT = 4
MAX_CONNECTIONS = 8
PING_SECONDS, IDLE_SECONDS = 20, 60
CONNECT_WAIT_SECONDS = 60
# After a restart: longer than an agent's reconnect backoff, about the 90 s it waits
# for a redelivery before it gives the task up.
READOPT_WAIT_SECONDS = 120
LINKED_PREFIX = "linked:"
TASK_TTL_SECONDS = 7200
PROMPT_TIMEOUT_SECONDS = 45 * 60  # when the agent names none
MAX_PEERS = 32
LIMITS = {
    "maxFrameBytes": MAX_FRAME_BYTES,
    "maxFrameValues": 16384,
    "maxStringBytes": 16384,
    "maxIdBytes": 128,
    "maxNameBytes": 256,
    "maxToolCallsPerModelCall": 128,
    "maxModelsPerTask": 32,
    "maxOpenPeerCalls": 1024,
    "maxOpenPrompts": 1024,
    "maxToolScopes": 64,
    "maxFailureMessageBytes": 2048,
    "maxPromptQuestions": 4,
    "maxPromptOptions": 4,
    "maxPromptTextBytes": 2048,
    "maxQuestionHeaderChars": 12,
    "maxApprovalArgs": 64,
    "maxApprovalArgsBytes": 65536,
    "maxDescriptionBytes": 4096,
    "maxSkills": 32,
    "maxSkillDescriptionBytes": 1024,
    "taskTtlSeconds": TASK_TTL_SECONDS,
    "maxCallDepth": 10,
    "maxConnectionsPerAgent": MAX_CONNECTIONS,
    "maxToolPayloadBytes": 262144,
}
AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
EVENT_KINDS = {
    "model_started",
    "model_finished",
    "model_failed",
    "tool_started",
    "tool_finished",
    "progress",
    "text",
    "thinking",
}


def _names(env, default):
    extra = [item.strip() for item in os.getenv(env, "").split(",") if item.strip()]
    return [default, *extra]


def validate_link(data):
    from nexus.core.studio_connections import env_name

    agent = data.get("agent")
    if not isinstance(agent, str) or not AGENT_NAME.fullmatch(agent):
        raise ValueError("Linked agent name uses letters, digits, '.', '_' or '-' (128 max)")
    if not data.get("token_env"):
        raise ValueError("Select the environment variable holding the agent's link token")
    if type(data.get("enabled", False)) is not bool:
        raise ValueError("Enabled must be true or false")
    peers = data.get("peers", [])
    if (
        not isinstance(peers, list)
        or len(peers) > MAX_PEERS
        or not all(
            isinstance(p, str) and AGENT_NAME.fullmatch(p.removeprefix(LINKED_PREFIX))
            for p in peers
        )
    ):
        raise ValueError(
            f"Peers are up to {MAX_PEERS} workspace agent IDs or {LINKED_PREFIX}<linked agent name>"
        )
    peers = list(dict.fromkeys(peers))
    names = [p.removeprefix(LINKED_PREFIX) for p in peers]
    if len(set(names)) != len(names):
        raise ValueError("A workspace agent and a linked agent peer share a name")
    if LINKED_PREFIX + agent in peers:
        raise ValueError("A linked agent cannot list itself as a peer")
    # protocol_version names the part format the shared result path validates.
    return {
        "transport": "link",
        "agent": agent,
        "token_env": env_name(data["token_env"]),
        "enabled": data.get("enabled", False),
        "protocol_version": "1.0",
        "streaming": True,
        "allow_private": False,
        "peers": peers,
    }


class LinkClosedError(Exception):
    def __init__(self, code, reason=""):
        super().__init__(reason)
        self.code, self.reason = code, reason


class WebSocket:
    """Server side of RFC 6455 over an upgraded request handler (text frames only)."""

    def __init__(self, handler):
        self.rfile, self.sock = handler.rfile, handler.connection
        self.lock = threading.Lock()
        self.last = time.monotonic()
        self.closed = False

    def _read(self, size):
        data = self.rfile.read(size)
        if len(data) < size:
            raise EOFError
        return data

    def recv(self):
        """Next text message, or None once the peer closed."""
        message, kind = bytearray(), None
        while True:
            first, second = self._read(2)
            if first & 0x70 or not second & 0x80:
                raise LinkClosedError(1002, "protocol error")
            final, opcode, size = first & 0x80, first & 0x0F, second & 0x7F
            if size == 126:
                size = int.from_bytes(self._read(2), "big")
            elif size == 127:
                size = int.from_bytes(self._read(8), "big")
            if opcode >= 8 and (size > 125 or not final):
                raise LinkClosedError(1002, "protocol error")
            if len(message) + size > MAX_FRAME_BYTES:
                raise LinkClosedError(1009, "message too large")
            mask = self._read(4)
            raw = self._read(size)
            pad = (mask * (size // 4 + 1))[:size]
            payload = (int.from_bytes(raw, "big") ^ int.from_bytes(pad, "big")).to_bytes(
                size, "big"
            )
            self.last = time.monotonic()
            if opcode == 9:
                self._send(10, payload)
            elif opcode == 8:
                self.close(1000)
                return None
            elif opcode in {0, 1, 2}:
                if (opcode == 0) == (kind is None):
                    raise LinkClosedError(1002, "protocol error")
                kind = kind or opcode
                message += payload
                if final:
                    if kind != 1:
                        raise LinkClosedError(4400, "frames are JSON text")
                    try:
                        return message.decode()
                    except UnicodeDecodeError:
                        raise LinkClosedError(1007, "invalid text") from None
            elif opcode != 10:
                raise LinkClosedError(1002, "protocol error")

    def _send(self, opcode, payload):
        size = len(payload)
        if size < 126:
            header = bytes([0x80 | opcode, size])
        elif size < 65536:
            header = bytes([0x80 | opcode, 126]) + size.to_bytes(2, "big")
        else:
            header = bytes([0x80 | opcode, 127]) + size.to_bytes(8, "big")
        with self.lock:
            if self.closed:
                raise EOFError
            self.sock.sendall(header + payload)

    def send(self, frame):
        data = json.dumps(frame, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > MAX_FRAME_BYTES:
            raise ValueError("Link frame exceeds the frame limit")
        self._send(1, data)

    def close(self, code, reason=""):
        try:
            self._send(8, code.to_bytes(2, "big") + reason.encode()[:120])
        except (OSError, EOFError):
            pass
        self.closed = True


def upgrade(handler, hub):
    """Authenticate and upgrade a request, then serve the link on this handler thread."""
    headers = handler.headers
    key = headers.get("Sec-WebSocket-Key", "")
    if (
        headers.get("Upgrade", "").lower() != "websocket"
        or "upgrade" not in headers.get("Connection", "").lower()
        or headers.get("Sec-WebSocket-Version") != "13"
        or not key
    ):
        return handler.send_payload(400, {"error": "Agent link requires a WebSocket upgrade"})
    name = next(
        (headers[h] for h in _names(COMPAT_HEADERS_ENV, AGENT_HEADER) if headers.get(h)), ""
    )
    bearer = headers.get("Authorization", "")
    try:
        if not bearer.startswith("Bearer "):
            raise PermissionError
        record = hub.authenticate(name, bearer.removeprefix("Bearer "))
    except PermissionError:
        return handler.send_payload(401, {"error": "Unknown linked agent or token"})
    offered = [p.strip() for p in headers.get("Sec-WebSocket-Protocol", "").split(",")]
    accepted = _names(COMPAT_PROTOCOLS_ENV, PROTOCOL)
    chosen = next((p for p in offered if p in accepted), None)
    accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()
    handler.close_connection = True
    handler.connection.settimeout(None)  # A linked agent may stay quiet for hours.
    handler.protocol_version = "HTTP/1.1"  # Clients reject a 101 on HTTP/1.0.
    handler.send_response(101)
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    if chosen:
        handler.send_header("Sec-WebSocket-Protocol", chosen)
    handler.end_headers()
    handler.wfile.flush()
    socket = WebSocket(handler)
    if not chosen:
        return socket.close(4400, f"subprotocol {PROTOCOL} required")
    hub.serve(record, name, _digest(bearer.removeprefix("Bearer ")), socket)


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _clip(value, limit=LIMITS["maxPromptTextBytes"]):
    """Text cut to at most ``limit`` UTF-8 bytes; non-text becomes empty."""
    if not isinstance(value, str):
        return ""
    return value.encode()[:limit].decode(errors="ignore")


def prompt_item(frame):
    """A prompt frame as a run's awaiting input, and its timeout; ValueError says why not."""
    rid = frame.get("requestId")
    if (
        not isinstance(rid, str)
        or not rid
        or len(rid.encode()) > LIMITS["maxIdBytes"]
        or any(c in rid for c in "/*>")
        or any(c.isspace() for c in rid)
    ):
        raise ValueError("the request id is not a short identifier")
    approval, questions = frame.get("approval"), frame.get("questions")
    if (approval is None) == (questions is None):
        raise ValueError("a prompt carries exactly one of an approval or questions")
    timeout = frame.get("timeoutSeconds")
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        timeout = PROMPT_TIMEOUT_SECONDS
    timeout = min(timeout, TASK_TTL_SECONDS)
    shown = {"message": _clip(frame.get("message"))}
    if approval is not None:
        tool = approval.get("tool") if isinstance(approval, dict) else None
        args = approval.get("args", {}) if isinstance(approval, dict) else None
        if not isinstance(tool, str) or not tool:
            raise ValueError("an approval names its tool")
        if (
            not isinstance(args, dict)
            or len(args) > LIMITS["maxApprovalArgs"]
            or len(json.dumps(args).encode()) > LIMITS["maxApprovalArgsBytes"]
        ):
            raise ValueError("approval arguments are not an object within the limits")
        tool = _clip(tool, LIMITS["maxNameBytes"])
        shown["approval"] = {"tool": tool, "args": args, "message": _clip(approval.get("message"))}
        name, schema = f"Approve {tool}", {"enum": ["approve", "deny"]}
    else:
        if (
            not isinstance(questions, list)
            or not 1 <= len(questions) <= LIMITS["maxPromptQuestions"]
            or not all(
                isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"]
                for q in questions
            )
        ):
            raise ValueError("questions are 1 to 4 objects, each with its text")
        shown["questions"] = []
        for q in questions:
            options = q.get("options") if isinstance(q.get("options"), list) else []
            if len(options) > LIMITS["maxPromptOptions"] or not all(
                isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"]
                for o in options
            ):
                raise ValueError("a question offers at most 4 labelled options")
            shown["questions"].append(
                {
                    "question": _clip(q["question"]),
                    "header": _clip(q.get("header"), LIMITS["maxQuestionHeaderChars"] * 4)[
                        : LIMITS["maxQuestionHeaderChars"]
                    ],
                    "options": [
                        {"label": _clip(o["label"]), "description": _clip(o.get("description"))}
                        for o in options
                    ],
                    "multiSelect": q.get("multiSelect") is True,
                }
            )
        count = len(questions)
        name = (
            "Answer the agent's question" if count == 1 else f"Answer the agent's {count} questions"
        )
        schema = (
            {"type": "string", "minLength": 1}
            if count == 1
            else {
                "type": "array",
                "items": {"type": "string"},
                "minItems": count,
                "maxItems": count,
            }
        )
    expires = datetime.now(UTC) + timedelta(seconds=timeout)
    item = {
        "id": rid,
        "name": name,
        "schema": schema,
        "link_prompt": shown,
        "expires_at": expires.isoformat(),
    }
    return item, timeout


def answer_frame(task_id, rid, item, value):
    """The prompt_answer frame for the user's value; ValueError when it does not fit the prompt."""
    frame = {"type": "prompt_answer", "taskId": task_id, "requestId": rid, "status": "answered"}
    if "approval" in item["link_prompt"]:
        if value not in {"approve", "deny"}:
            raise ValueError("Answer approve or deny")
        return {**frame, "approved": value == "approve"}
    answers = [value] if isinstance(value, str) else value
    count = len(item["link_prompt"]["questions"])
    if (
        not isinstance(answers, list)
        or len(answers) != count
        or not all(isinstance(a, str) and a.strip() for a in answers)
    ):
        raise ValueError(f"Give {count} answer{'s' if count > 1 else ''}")
    fitted = [_clip(a) for a in answers]
    return {**frame, "answers": fitted, **({"truncated": True} if fitted != answers else {})}


class AgentLinkHub:
    """Connections, cards and open tasks of linked agents in this Studio process."""

    def __init__(self, studio):
        self.studio = studio
        # Reentrant: _pump lists peers, which reads cards, while holding it.
        self.lock = threading.RLock()
        self.connections = {}
        self.cards = {}
        self.tasks = {}
        self.pending = {}
        self.deliveries = {}
        self.counter = 0
        # Saved tasks survive a restart; SQL state would need a lease-aware handover.
        self.persist = not studio.sql_state

    # Registry and authentication

    def _records(self, name):
        return [
            record
            for record in self.studio.catalog.list("externalagents")
            if record["data"].get("transport") == "link" and record["data"].get("agent") == name
        ]

    def _record(self, name):
        records = self._records(name) if AGENT_NAME.fullmatch(name or "") else []
        # A name registered twice is ambiguous; neither record may connect.
        if len(records) != 1 or not records[0]["data"].get("enabled"):
            raise PermissionError
        return records[0], os.getenv(records[0]["data"]["token_env"], "")

    def authenticate(self, name, token):
        record, expected = self._record(name)
        if not expected or not hmac.compare_digest(expected.encode(), token.encode()):
            raise PermissionError
        return record

    def _still_authorized(self, connection):
        """The agent's current record, or None once it is removed, disabled or re-keyed."""
        try:
            record, token = self._record(connection.agent)
        except PermissionError:
            return None
        if (
            token
            and record["id"] == connection.record_id
            and hmac.compare_digest(_digest(token), connection.token_digest)
        ):
            return record
        return None

    def peers(self, record):
        """The agents this linked agent may call, as the peers frame lists them."""
        return [entry for entry, _ in self._peer_targets(record)]

    def _peer_targets(self, record):
        """(peers-frame entry, linked record id or None) for each callable peer."""
        listed = []
        for peer in record["data"].get("peers", []):
            if peer.startswith(LINKED_PREFIX):
                name = peer.removeprefix(LINKED_PREFIX)
                try:
                    linked, _ = self._record(name)
                    self.studio.resource_lifecycle.assert_launch("externalagents:" + linked["id"])
                except (ValueError, FileNotFoundError, PermissionError):
                    continue  # removed, disabled, ambiguous or archived: not offered
                with self.lock:
                    card = self.cards.get(linked["id"])
                if card is None:
                    continue  # not connected since Studio started: a call could only time out
                meta = {"name": card["name"], "description": card["description"]}
                skills = card["skills"][: LIMITS["maxSkills"]]
                target = linked["id"]
            else:
                name = peer
                try:
                    document = self.studio.definition("agents", name)
                    meta = (
                        document.get("metadata")
                        if isinstance(document.get("metadata"), dict)
                        else {}
                    )
                    self.studio.resource_lifecycle.assert_launch("agents:" + name)
                except (ValueError, FileNotFoundError, PermissionError):
                    continue  # removed, broken or archived: not offered
                skills, target = [], None
            listed.append(
                (
                    {
                        "name": name,
                        "displayName": _clip(meta.get("name"), LIMITS["maxNameBytes"]),
                        "description": _clip(
                            meta.get("description"), LIMITS["maxDescriptionBytes"]
                        ),
                        "skills": skills,
                    },
                    target,
                )
            )
        return listed

    # Connections

    def serve(self, record, name, token_digest, socket):
        connection = SimpleNamespace(
            id=uuid.uuid4().hex,
            record_id=record["id"],
            agent=name,
            token_digest=token_digest,
            socket=socket,
            consuming=False,
            retired=False,
            inflight=set(),
        )
        with self.lock:
            open_count = sum(c.record_id == record["id"] for c in self.connections.values())
            if open_count >= MAX_CONNECTIONS:
                return socket.close(4409, "too many connections for the agent")
            self.connections[connection.id] = connection
        stop = threading.Event()
        threading.Thread(target=self._keepalive, args=(socket, stop), daemon=True).start()
        try:
            socket.send(
                {
                    "type": "welcome",
                    "protocol": FRAME_VERSION,
                    "agent": name,
                    "connection": connection.id,
                    "maxInflight": MAX_INFLIGHT,
                    "limits": LIMITS,
                    "enabled": True,
                }
            )
            socket.send({"type": "peers", "peers": self.peers(record)})
            while (text := socket.recv()) is not None:
                try:
                    frame = json.loads(text)
                except ValueError:
                    frame = None
                if not isinstance(frame, dict):
                    self._error(connection, "bad_message", "frames are JSON objects")
                    continue
                self._handle(connection, frame)
        except LinkClosedError as closed:
            socket.close(closed.code, closed.reason)
        except (OSError, EOFError, ValueError):
            pass
        finally:
            stop.set()
            socket.close(1000)
            self._drop(connection)

    def _keepalive(self, socket, stop):
        while not stop.wait(PING_SECONDS):
            if time.monotonic() - socket.last > IDLE_SECONDS:
                socket.close(4408, "idle")
                try:
                    socket.sock.shutdown(2)
                except OSError:
                    pass
                return
            try:
                socket._send(9, b"")
            except (OSError, EOFError):
                return

    def _drop(self, connection):
        with self.studio.lock, self.lock:
            self.connections.pop(connection.id, None)
            for task_id in connection.inflight:
                task = self.tasks.get(task_id)
                if task and not task.answered:
                    task.connection, task.redelivered = None, True
                    self.pending.setdefault(task.record_id, deque()).appendleft(task_id)
            for delivery in [d for d in self.deliveries if d[0] == connection.id]:
                del self.deliveries[delivery]
            sends = self._pump(connection.record_id)
        self._flush(sends)

    def _error(self, connection, code, message, ref="", **extra):
        self._flush(
            [
                (
                    connection.socket,
                    {"type": "error", "code": code, "message": message, "ref": ref[:128], **extra},
                )
            ]
        )

    def _handle(self, connection, frame):
        kind = frame.get("type")
        if kind == "describe":
            return self._describe(connection, frame.get("agent"))
        if kind == "consume":
            with self.studio.lock, self.lock:
                if connection.record_id not in self.cards:
                    sends = None
                else:
                    connection.consuming = not connection.retired
                    sends = self._pump(connection.record_id)
            if sends is None:
                return self._error(
                    connection, "bad_message", "send describe before consume", frame="consume"
                )
            return self._flush(sends)
        if kind == "retire":
            connection.retired, connection.consuming = True, False
            return None
        if kind in {"ack", "nack"}:
            return self._settle(connection, frame, kind == "nack")
        if kind in {"event", "result", "prompt"}:
            task_id = frame.get("taskId")
            with self.lock:
                task = self.tasks.get(task_id) if isinstance(task_id, str) else None
                if task is None or task.connection != connection.id or task.answered:
                    task = None
                elif kind == "result":
                    task.answered = True
            if task is None:
                return self._error(
                    connection, "unknown_task", "not an open task of this connection", str(task_id)
                )
            if kind == "prompt":
                return self._prompt(connection, task, frame)
            if kind == "event" and (
                not isinstance(frame.get("event"), dict)
                or frame["event"].get("kind") not in EVENT_KINDS
            ):
                return self._error(connection, "unknown_type", "unknown event kind", task_id)
            return task.post(frame)
        if kind == "peer_call":
            return self._peer_call(connection, frame)
        if kind == "peer_cancel":
            sub = frame.get("subtaskId")
            with self.lock:
                task = next(
                    (
                        t
                        for t in self.tasks.values()
                        if t.connection == connection.id and sub in t.calls
                    ),
                    None,
                )
            if task:
                task.post({"type": "_peer_cancel", "subtaskId": sub})
            return None
        return self._error(connection, "unknown_type", "unknown frame type")

    def _describe(self, connection, agent):
        if not isinstance(agent, dict) or len(json.dumps(agent, default=str)) > 256 * 1024:
            return self._error(connection, "limit", "agent card too large", frame="describe")

        def text(value, limit):
            return value[:limit] if isinstance(value, str) else ""

        skills = agent.get("skills") if isinstance(agent.get("skills"), list) else []
        tools = agent.get("tools") if isinstance(agent.get("tools"), list) else []
        description = agent.get("description") if isinstance(agent.get("description"), str) else ""
        if (
            len(skills) > LIMITS["maxSkills"]
            or len(description.encode()) > LIMITS["maxDescriptionBytes"]
        ):
            return self._error(connection, "limit", "agent card over limits", frame="describe")
        declared = agent.get("declared") if isinstance(agent.get("declared"), dict) else {}
        card = {
            "name": text(agent.get("displayName"), 200) or connection.agent,
            "description": description,
            "version": text(agent.get("version"), 64),
            "skills": [
                {
                    "id": text(s.get("id"), 128),
                    "name": text(s.get("name"), 256),
                    "description": text(s.get("description"), 1024),
                }
                for s in skills
                if isinstance(s, dict)
            ],
            "tools": [
                {"name": text(t.get("name"), 256), "description": text(t.get("description"), 1024)}
                for t in tools[:128]
                if isinstance(t, dict)
            ],
            "framework": text(declared.get("framework"), 128),
        }
        with self.lock:
            self.cards[connection.record_id] = card
            sends = self._pump(connection.record_id)
        self._flush(sends)

    def card(self, record):
        with self.lock:
            card = self.cards.get(record["id"])
            connected = any(
                c.record_id == record["id"] and c.consuming for c in self.connections.values()
            )
        if card is None:
            raise ValueError("Linked agent has not connected yet; start it with its link token")
        return {
            "id": record["id"],
            "name": card["name"],
            "description": card["description"],
            "skills": card["skills"],
            "tools": card["tools"],
            "endpoint": None,
            "protocol_version": "1.0",
            "transport": "link",
            "connected": connected,
            "streaming": True,
            "push_notifications": False,
            "input_modes": ["*/*"],
            "output_modes": ["*/*"],
        }

    # Tasks

    def _pump(self, record_id):
        """Deliver queued tasks to free consuming connections; returns frames to send."""
        sends, queue = [], self.pending.get(record_id) or deque()
        while queue:
            free = [
                c
                for c in self.connections.values()
                if c.record_id == record_id
                and c.consuming
                and not c.retired
                and len(c.inflight) < MAX_INFLIGHT
            ]
            if not free:
                break
            connection = min(free, key=lambda c: len(c.inflight))
            record = self._still_authorized(connection)
            if record is None:
                connection.consuming = False
                sends.append((connection.socket, None))
                continue
            task = self.tasks.get(queue.popleft())
            if task is None:
                continue
            self.counter += 1
            connection.inflight.add(task.id)
            task.connection = connection.id
            self.deliveries[(connection.id, self.counter)] = task.id
            frame = {
                "type": "task",
                "delivery": self.counter,
                "taskId": task.id,
                "task": task.body,
                **({"redelivered": True} if task.redelivered else {}),
            }
            # Peers may have changed since the connection opened.
            sends.append((connection.socket, {"type": "peers", "peers": self.peers(record)}))
            sends.append((connection.socket, frame))
            # Answers given while the agent was away; it ignores ones it no longer waits for.
            sends.extend((connection.socket, held) for held in task.held.values())
            task.post({"type": "_delivered"})
        return sends

    def _flush(self, sends):
        for socket, frame in sends:
            try:
                if frame is None:
                    socket.close(4401, "the link token no longer works")
                    socket.sock.shutdown(2)
                else:
                    socket.send(frame)
            except (OSError, EOFError, ValueError):
                pass

    def _settle(self, connection, frame, give_back):
        delivery = frame.get("delivery")
        with self.studio.lock, self.lock:
            task_id = self.deliveries.pop((connection.id, delivery), None)
            task = self.tasks.get(task_id)
            sends = None
            if task_id is not None:
                connection.inflight.discard(task_id)
                if give_back and task and not task.answered:
                    task.connection, task.redelivered = None, True
                    self.pending.setdefault(task.record_id, deque()).append(task_id)
                sends = self._pump(connection.record_id)
        if sends is None:
            return self._error(connection, "unknown_delivery", "unknown delivery", str(delivery))
        return self._flush(sends)

    def submit(self, record_id, task_id, body, run_id=None, *, payload=None, saved=None):
        """Queue a task. With ``payload`` it is saved for a restart; ``saved`` restores one."""
        loop, queue = asyncio.get_running_loop(), asyncio.Queue()

        def post(frame):
            loop.call_soon_threadsafe(queue.put_nowait, frame)

        task = SimpleNamespace(
            id=task_id,
            run_id=run_id or task_id,
            record_id=record_id,
            body=body,
            connection=None,
            redelivered=saved is not None,
            answered=False,
            prompts={},
            held=dict(saved["held"]) if saved else {},
            calls={},
            queue=queue,
            post=post,
            payload=payload if self.persist else None,
        )
        now, wall = time.monotonic(), time.time()
        for rid, prompt in (saved or {}).get("prompts", {}).items():
            # Deadlines are saved as wall-clock times; a lapsed one expires at once.
            task.prompts[rid] = SimpleNamespace(
                item=prompt["item"],
                expires=prompt["expires"],
                deadline=now + prompt["expires"] - wall,
            )
        with self.studio.lock, self.lock:
            if task_id in self.tasks:
                raise ValueError("This run already has an open linked task")
            self.tasks[task_id] = task
            self.pending.setdefault(record_id, deque()).append(task_id)
            self._save(task)
            sends = self._pump(record_id)
        self._flush(sends)
        return task

    def _save(self, task):
        """Write a saved task's held answers and open prompts; call with ``self.lock`` held."""
        if task.payload is None:
            return
        self.studio._write(
            self.studio._path("link-tasks", task.id),
            {
                "format": "nexus-link-task/v1",
                "task_id": task.id,
                "run_id": task.run_id,
                "record_id": task.record_id,
                "body": task.body,
                "payload": task.payload,
                "held": task.held,
                "prompts": {
                    rid: {"item": p.item, "expires": p.expires} for rid, p in task.prompts.items()
                },
            },
        )

    def readopt(self, submit):
        """At startup: queue each saved task's run again; ``submit(run_id, payload)`` runs it."""
        if not self.persist:
            return
        for saved in self.studio.records("link-tasks", limit=None):
            path = self.studio._path("link-tasks", saved["task_id"])
            try:
                run = self.studio.run(saved["run_id"])
                remote_path = self.studio._path("external-runs", saved["run_id"])
                remote = self.studio._read(remote_path)
            except (ValueError, FileNotFoundError, OSError):
                path.unlink(missing_ok=True)
                continue
            if run["status"] not in {"queued", "running", "waiting", "interrupted"} or run.get(
                "cancel_requested"
            ):
                path.unlink(missing_ok=True)
                continue
            remote["status"] = "working"
            self.studio._write(remote_path, remote)
            self.studio._update_run(
                run["id"],
                status="queued",
                error=None,
                # Shown again from the saved prompts once the task is resubmitted.
                awaiting_input=[i for i in run.get("awaiting_input", []) if "link_prompt" not in i],
                recovery_note="Studio restarted; the task is delivered to the linked agent again.",
            )
            submit(run["id"], {**saved["payload"], "link_readopt": saved["task_id"]})

    def cancel(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            connection = self.connections.get(task.connection) if task else None
        if connection:
            self._flush([(connection.socket, {"type": "cancel", "taskId": task_id})])

    def finish(self, task_id, keep=False):
        """Forget an open task; ``keep`` leaves a saved one for the next start."""
        with self.lock:
            task = self.tasks.pop(task_id, None)
            if task and task.payload is not None and not keep:
                self.studio._path("link-tasks", task_id).unlink(missing_ok=True)
            if task:
                pending = self.pending.get(task.record_id)
                if pending and task_id in pending:
                    pending.remove(task_id)
                connection = self.connections.get(task.connection)
                if connection:
                    connection.inflight.discard(task_id)

    # Prompts

    def _prompt(self, connection, task, frame):
        rid = frame.get("requestId")
        try:
            item, timeout = prompt_item(frame)
        except ValueError as problem:
            return self._error(
                connection,
                "bad_message",
                str(problem),
                task.id,
                frame="prompt",
                **({"requestId": rid} if isinstance(rid, str) else {}),
            )
        with self.lock:
            held = task.held.get(rid)
            fresh = not held and rid not in task.prompts
            if fresh and len(task.prompts) >= LIMITS["maxOpenPrompts"]:
                fresh = None
            elif fresh:
                task.prompts[rid] = SimpleNamespace(
                    item=item, deadline=time.monotonic() + timeout, expires=time.time() + timeout
                )
                self._save(task)
        if held:  # asked again after a reconnect: answer as before
            return self._flush([(connection.socket, held)])
        if fresh is None:
            return self._error(
                connection,
                "too_many_prompts",
                "too many open prompts",
                task.id,
                frame="prompt",
                requestId=rid,
            )
        if fresh:
            task.post({"type": "_prompt"})
        return None

    def _reply(self, task, rid, frame):
        """Send a prompt's answer now if the agent is connected, and hold it for a redelivery."""
        with self.lock:
            task.prompts.pop(rid, None)
            task.held[rid] = frame
            if task.id in self.tasks:
                self._save(task)
            connection = self.connections.get(task.connection)
        if connection:
            self._flush([(connection.socket, frame)])

    def _expire(self, task):
        """Answer timed-out prompts; seconds until the next prompt deadline."""
        now = time.monotonic()
        with self.lock:
            open_prompts = list(task.prompts.items())
        expired = [rid for rid, prompt in open_prompts if prompt.deadline <= now]
        for rid in expired:
            frame = {
                "type": "prompt_answer",
                "taskId": task.id,
                "requestId": rid,
                "status": "timed_out",
            }
            self._reply(task, rid, frame)
        if expired:
            self._show(task.run_id)
        return min(
            [p.deadline - now for rid, p in open_prompts if rid not in expired],
            default=TASK_TTL_SECONDS,
        )

    def answer(self, run_id, values):
        """The user's answers to open prompts, keyed by request id."""
        if not isinstance(values, dict) or not values:
            raise ValueError("Supply values for the pending input IDs")
        with self.lock:
            owners = {
                rid: task
                for task in self.tasks.values()
                if task.run_id == run_id
                for rid in task.prompts
            }
        if not owners or set(values) - set(owners):
            raise ValueError("This question was answered, expired or is no longer open")
        frames = {
            rid: answer_frame(owners[rid].id, rid, owners[rid].prompts[rid].item, value)
            for rid, value in values.items()
        }
        for rid, frame in frames.items():
            self._reply(owners[rid], rid, frame)
        self._show(run_id)
        return self.studio.run(run_id)

    def prompting(self, run_id):
        with self.lock:
            return any(t.prompts for t in self.tasks.values() if t.run_id == run_id)

    def _show(self, run_id):
        """Mirror the run's open prompts as awaiting inputs, beside any of the run's own."""
        with self.studio.lock:
            with self.lock:
                items = [
                    p.item
                    for t in self.tasks.values()
                    if t.run_id == run_id
                    for p in t.prompts.values()
                ]
            run = self.studio.run(run_id)
            current = run.get("awaiting_input", [])
            items = [i for i in current if "link_prompt" not in i] + items
            if items == current:
                return
            # Only a linked agent's own run pauses as waiting; a workflow run in
            # "waiting" would count as paused, so its nodes' prompts leave it running.
            if run.get("kind") != "external" or run["status"] not in {"running", "waiting"}:
                self.studio._update_run(run_id, awaiting_input=items)
            else:
                self.studio._update_run(
                    run_id, awaiting_input=items, status="waiting" if items else "running"
                )

    # Peers

    def _peer_call(self, connection, frame):
        sub, peer, text = frame.get("subtaskId"), frame.get("peer"), frame.get("text")
        ref = sub if isinstance(sub, str) else ""
        if not ref or len(ref.encode()) > LIMITS["maxIdBytes"]:
            return self._error(connection, "bad_message", "subtaskId is not a short identifier")
        with self.lock:
            task = self.tasks.get(frame.get("parentTaskId"))
            if task is None or task.connection != connection.id or task.answered:
                task = None
        if task is None:
            return self._error(
                connection, "unknown_task", "not an open task of this connection", ref
            )
        record = self._still_authorized(connection)
        allowed = (
            {entry["name"]: target for entry, target in self._peer_targets(record)}
            if record
            else {}
        )
        if peer not in allowed:
            return self._error(connection, "forbidden", "this agent may not call that peer", ref)
        if not isinstance(text, str) or not text.strip() or len(text) > 16000:
            return self._error(connection, "bad_message", "peer text is 1 to 16000 characters", ref)
        with self.lock:
            fresh = sub not in task.calls and sub not in task.held
            full = len(task.calls) >= LIMITS["maxOpenPeerCalls"]
            if fresh and not full:
                task.calls[sub] = None
        if full and fresh:
            return self._error(connection, "too_many_calls", "too many open peer calls", ref)
        if fresh:
            task.post(
                {
                    "type": "_peer_call",
                    "subtaskId": sub,
                    "peer": peer,
                    "text": text,
                    "linked": allowed[peer],
                    "caller": connection.agent,
                }
            )
        elif sub in task.held:
            self._flush([(connection.socket, task.held[sub])])
        return None

    async def _run_peer(self, task, run_id, payload, call):
        """One peer call, as delegation runs a specialist: in this run, as its requester."""
        studio, sub, peer = self.studio, call["subtaskId"], call["peer"]
        studio.execution.record(run_id, "delegation", agent_id=peer, status="running")
        status, frame = "failed", {"type": "peer_result", "subtaskId": sub}
        try:
            from nexus.core.studio_run_limits import delegate

            delegate(studio, run_id)
            if call.get("linked"):
                depth = task.body.get("callDepth", 0) + 1
                if depth > LIMITS["maxCallDepth"]:
                    raise ValueError("the peer call depth limit is reached")
                profile = studio.external.profile(call["linked"])
                result, trace = await self._linked(
                    run_id, payload, profile, call["text"], depth=depth, caller=call["caller"]
                )
                text = result.get("text") if isinstance(result.get("text"), str) else ""
                if not text and result.get("data") is not None:
                    text = json.dumps(result["data"], ensure_ascii=False)
                text = text or trace.streamed
            else:
                request = {
                    "requester_nexus_id": payload.get("requester_nexus_id"),
                    "agent_id": peer,
                }
                result = await studio._invoke(request, call["text"], run_id)
                text = result.output if isinstance(result.output, str) else str(result.output)
            fitted = _clip(text, LIMITS["maxStringBytes"])
            frame.update(
                state="completed", text=fitted, **({"truncated": True} if fitted != text else {})
            )
            status = "completed"
        except asyncio.CancelledError:
            status = "interrupted"
            frame.update(state="canceled", text="")
            raise
        except Exception as exc:
            from nexus.core.studio_execution import _label

            frame.update(state="failed", text=f"{peer} failed: {_label(str(exc), 500)}")
        finally:
            studio.execution.record(run_id, "delegation", agent_id=peer, status=status)
            with self.lock:
                task.calls.pop(sub, None)
            self._reply(task, sub, frame)

    # Execution

    @staticmethod
    def _body(trace_id, actor, text, *, files=(), data=None, context=""):
        return {
            "contextId": context,
            "text": text,
            "files": list(files),
            **({"input": data} if data is not None else {}),
            "sessionBehavior": "session",
            "user": {"id": actor or "desktop"},
            "callDepth": 0,
            "trigger": "interactive",
            "traceId": trace_id,
            "calledBy": "",
            "canPromptUser": True,
            "grantedToolScopes": [],
            "requestContext": dict.fromkeys(
                (
                    "systemPurpose",
                    "responseFormat",
                    "projectId",
                    "conversationContext",
                    "userProfile",
                    "userTimezone",
                ),
                "",
            ),
            "metadata": {},
        }

    async def _converse(self, task, payload, trace, on_delivered=None, connect_wait=None):
        """Wait out one task: deliver it, follow its events, prompts and peer calls; its result frame."""
        started, delivered = time.monotonic(), False
        stopping = False
        try:
            while True:
                nearest = self._expire(task)
                limit = TASK_TTL_SECONDS if delivered else (connect_wait or CONNECT_WAIT_SECONDS)
                remaining = started + limit - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "Linked agent did not answer in time"
                        if delivered
                        else "Linked agent is not connected; start it and send again"
                    )
                try:
                    frame = await asyncio.wait_for(task.queue.get(), min(remaining, nearest))
                except TimeoutError:
                    continue
                if frame["type"] == "_delivered":
                    if not delivered:
                        delivered, started = True, time.monotonic()
                        if on_delivered:
                            on_delivered()
                elif frame["type"] == "event":
                    trace.event(frame["event"])
                elif frame["type"] == "_prompt":
                    self._show(task.run_id)
                elif frame["type"] == "_peer_call":
                    task.calls[frame["subtaskId"]] = asyncio.create_task(
                        self._run_peer(task, task.run_id, payload, frame)
                    )
                elif frame["type"] == "_peer_cancel":
                    running = task.calls.get(frame["subtaskId"])
                    if running:
                        running.cancel()
                else:
                    return frame
        except asyncio.CancelledError:
            # Studio stopping: the agent keeps the task and the next start delivers it again.
            stopping = self.studio.closing and task.payload is not None
            if not stopping:
                self.cancel(task.id)
            raise
        finally:
            for running in list(task.calls.values()):
                if running:
                    running.cancel()
            self.finish(task.id, keep=stopping)
            if not stopping:
                self._show(task.run_id)

    async def execute(self, external, run_id, payload, profile):
        """An external-agent run of a linked agent."""
        studio = self.studio
        actor = payload.get("requester_nexus_id")
        if payload.get("external_callbacks") or payload.get("external_resume_id"):
            raise ValueError("Linked agents do not use callbacks or continuations")
        saved = None
        if payload.get("link_readopt"):
            saved = studio._read(studio._path("link-tasks", payload["link_readopt"]))
            payload = {k: v for k, v in payload.items() if k != "link_readopt"}
            record = studio._read(studio._path("external-runs", run_id))
            external.assert_binding(profile, record)
            body = saved["body"]
        else:
            studio.spend_limits.check(actor)
            card = self.card(profile)
            parts = external.content.parts(payload, profile, card, actor)
            body = self._body(
                run_id,
                actor,
                parts[0]["text"],
                files=[
                    {"name": p["filename"], "mimeType": p["mediaType"], "bytes": p["raw"]}
                    for p in parts
                    if "raw" in p
                ],
                data=next((p["data"] for p in parts if "data" in p), None),
                context=payload.get("session_id") or "",
            )
            from nexus.core.studio_external_content import binding

            record = {
                "id": run_id,
                "owner_id": actor,
                "agent_id": profile["id"],
                "card": card,
                "status": "sending",
                "profile_binding": binding(profile),
            }
            studio._write(studio._path("external-runs", run_id), record)

        def delivered():
            record["status"] = "working"
            studio._write(studio._path("external-runs", run_id), record)
            studio._update_run(run_id, remote_status="working")

        task = self.submit(profile["id"], run_id, body, payload=payload, saved=saved)
        if saved and saved.get("prompts"):
            self._show(run_id)
        trace = LinkTrace(studio, run_id, actor, profile["data"]["agent"])
        try:
            frame = await self._converse(
                task, payload, trace, delivered, READOPT_WAIT_SECONDS if saved else None
            )
            # Close the live stream first: the published answer is authoritative.
            trace.close(frame.get("state") == "completed")
            output = self._result(external, record, profile, actor, frame, trace)
            record.update(status="completed", output=output)
            return output
        except asyncio.CancelledError:
            if not (studio.closing and self.persist):
                record["status"] = "canceled"
            raise
        except BaseException:
            if record["status"] != "completed":
                record["status"] = "failed"
            raise
        finally:
            trace.close(False)
            studio._write(studio._path("external-runs", run_id), record)

    async def run_node(self, run_id, payload, profile_id, text, data=None):
        """A workflow agent node run by a linked agent: its text, or its data when it sends some."""
        profile = self.studio.external.profile(profile_id)
        if profile["data"].get("transport") != "link":
            raise ValueError("Workflow nodes run linked agents, not A2A agents")
        self.studio.resource_lifecycle.assert_launch("externalagents:" + profile_id)
        frame, trace = await self._linked(run_id, payload, profile, text, data=data)
        if frame.get("files"):
            raise ValueError("Linked agent returned files; a workflow node takes text or data")
        if frame.get("data") is not None:
            return frame["data"]
        return frame.get("text") if isinstance(frame.get("text"), str) else trace.streamed

    async def _linked(self, run_id, payload, profile, text, *, data=None, depth=0, caller=""):
        """One task of a linked agent inside another run: its completed result frame and trace."""
        actor = payload.get("requester_nexus_id")
        self.studio.spend_limits.check(actor)
        task_id = f"{run_id}-{uuid.uuid4().hex[:12]}"
        body = {
            **self._body(run_id, actor, text, data=data),
            "callDepth": depth,
            "calledBy": caller,
        }
        task = self.submit(profile["id"], task_id, body, run_id=run_id)
        trace = LinkTrace(self.studio, run_id, actor, profile["data"]["agent"], live=False)
        try:
            frame = await self._converse(task, payload, trace)
        finally:
            trace.close(False)
        if frame.get("state") != "completed":
            self._failure(frame)
        return frame, trace

    @staticmethod
    def _result(external, record, profile, actor, frame, trace):
        state = frame.get("state")
        if state == "completed":
            text = frame.get("text") if isinstance(frame.get("text"), str) else ""
            text = text or trace.streamed
            parts = [{"text": text}] if text else []
            if frame.get("data") is not None:
                parts.append({"data": frame["data"], "mediaType": "application/json"})
            for file in frame.get("files") or []:
                if not isinstance(file, dict):
                    raise ValueError("Linked agent returned an invalid file")
                parts.append(
                    {
                        "raw": file.get("bytes"),
                        "filename": file.get("name") or "attachment.bin",
                        "mediaType": file.get("mimeType") or "application/octet-stream",
                    }
                )
            return external.publish_result(
                record, [{"parts": parts}] if parts else [], profile, actor
            )
        AgentLinkHub._failure(frame)

    @staticmethod
    def _failure(frame):
        from nexus.core.studio_execution import _label

        state = frame.get("state")
        error = frame.get("error") if isinstance(frame.get("error"), dict) else {}
        if state == "canceled":
            raise ValueError("Linked agent canceled the task")
        if error.get("category"):
            raise ValueError(f"Linked agent model call failed ({_label(error['category'], 40)})")
        message = error.get("message") or frame.get("text") or "internal error"
        raise ValueError("Linked agent failed: " + _label(message, 2048))


class LinkTrace:
    """Content-free steps and token usage from a linked task's events."""

    def __init__(self, studio, run_id, actor, agent, live=True):
        self.studio, self.run_id, self.actor, self.agent = studio, run_id, actor, agent
        self.live = live  # stream text into the run's conversation
        self.models, self.tools = {}, {}
        self.stream, self.streamed = None, ""

    def _record(self, kind, **fields):
        self.studio.execution.record(self.run_id, kind, **fields)

    def event(self, event):
        from nexus.core.studio_otel import record_model, record_tool

        kind = event["kind"]
        model = str(event.get("model") or "unknown")[:256]
        if kind == "model_started":
            identity = uuid.uuid4().hex
            self.models[model] = (identity, time.monotonic())
            self._record(
                "invocation",
                status="running",
                source_id=identity,
                agent=self.agent,
                provider="agent-link",
                model=model,
            )
        elif kind in {"model_finished", "model_failed"}:
            identity, started = self.models.pop(model, (uuid.uuid4().hex, time.monotonic()))
            status = "completed" if kind == "model_finished" else "failed"
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            record_model(
                self.studio,
                self.run_id,
                self.actor,
                self.agent,
                identity=identity,
                provider="agent-link",
                model=str(event.get("pricingKey") or model)[:256],
                status=status,
                duration=time.monotonic() - started,
                counts={
                    key: usage[key]
                    for key in ("input", "output", "cachedInput", "cacheWrite", "reasoning")
                    if type(usage.get(key)) is int and usage[key] >= 0
                },
            )
        elif kind in {"tool_started", "tool_finished"}:
            call = str(event.get("callId") or uuid.uuid4().hex)[:128]
            name = str(event.get("name") or "tool")[:256]
            identity = "link-" + hashlib.sha256(f"{self.run_id}:{call}".encode()).hexdigest()[:32]
            if kind == "tool_started":
                self.tools[call] = time.monotonic()
                return self._record("tool", tool=name, status="running", source_id=identity)
            started = self.tools.pop(call, time.monotonic())
            record_tool(
                self.studio,
                self.run_id,
                self.actor,
                identity=identity,
                tool=name,
                ok=event.get("failed") is not True,
                duration=time.monotonic() - started,
            )
        elif kind == "progress":
            self._record("progress", message=str(event.get("text") or ""))
        elif kind == "text" and isinstance(event.get("text"), str) and not self.live:
            self.streamed += event["text"]
        elif kind == "text" and isinstance(event.get("text"), str):
            if self.stream is None:
                self.stream = uuid.uuid4().hex
                self.studio.conversations.begin(self.run_id, self.stream)
            self.streamed += event["text"]
            self.studio.conversations.delta(self.run_id, event["text"], self.stream)
        return None

    def close(self, success):
        if self.stream:
            self.studio.conversations.finish(
                self.run_id, self.stream, SimpleNamespace(success=success, output=self.streamed)
            )
            self.stream = None
