import base64
import hashlib
import json
import os
import socket
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from nexus.core import studio_agent_link
from nexus.core.studio import StudioService
from nexus.studio import make_studio_handler

TOKEN = "synthetic-link-token-local-only-1234"


class Client:
    """Minimal masked WebSocket client speaking the link frames."""

    def __init__(self, port, *, name="claims-triage", token=TOKEN, protocol=None, header=None):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            "GET /api/link/v1/connect HTTP/1.1",
            f"Host: 127.0.0.1:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Protocol: {protocol or studio_agent_link.PROTOCOL}",
            f"Authorization: Bearer {token}",
            f"{header or studio_agent_link.AGENT_HEADER}: {name}",
        ]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.file = self.sock.makefile("rb")
        self.key = key
        self.status_line = self.file.readline().decode()
        self.status = int(self.status_line.split()[1])
        self.headers = {}
        while (line := self.file.readline().decode().strip()) != "":
            name_, value = line.split(":", 1)
            self.headers[name_.lower()] = value.strip()

    def send(self, frame):
        data, mask = json.dumps(frame).encode(), os.urandom(4)
        size = len(data)
        header = (
            bytes([0x81, 0x80 | size]) if size < 126 else bytes([0x81, 0xFE]) + size.to_bytes(2)
        )
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        while True:
            first, second = self.file.read(2)
            size = second & 0x7F
            if size == 126:
                size = int.from_bytes(self.file.read(2))
            elif size == 127:
                size = int.from_bytes(self.file.read(8))
            payload = self.file.read(size)
            if first & 0x0F == 9:
                continue
            if first & 0x0F == 8:
                return {"type": "_close", "code": int.from_bytes(payload[:2])}
            return json.loads(payload)

    def until(self, kind):
        while (frame := self.recv())["type"] != kind:
            pass
        return frame

    def ready(self):
        assert self.recv()["type"] == "welcome"
        assert self.recv() == {"type": "peers", "peers": []}
        self.send({"type": "describe", "agent": {"displayName": "Claims", "description": "Triage"}})
        self.send({"type": "consume"})

    def close(self):
        self.sock.shutdown(socket.SHUT_RDWR)
        self.file.close()
        self.sock.close()


@pytest.fixture
def link(tmp_path, monkeypatch):
    monkeypatch.setenv("LINK_TEST_TOKEN", TOKEN)
    studio = StudioService(tmp_path)
    record = studio.catalog.save(
        "externalagents",
        {
            "name": "Claims",
            "data": {
                "transport": "link",
                "agent": "claims-triage",
                "token_env": "LINK_TEST_TOKEN",
                "enabled": True,
            },
        },
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf-test"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield studio, record, server.server_port
    server.shutdown()
    server.server_close()
    studio.close()


def wait(studio, run_id, *statuses):
    for _ in range(500):
        run = studio.run(run_id)
        if run["status"] in statuses:
            return run
        time.sleep(0.01)
    pytest.fail(f"run stayed {studio.run(run_id)['status']}")


def start(studio, record, text="Triage claim 42"):
    return studio.start_run({"kind": "external", "external_agent_id": record["id"], "task": text})


def test_linked_agent_runs_a_task_reporting_steps_usage_and_answer(link):
    studio, record, port = link
    agent = Client(port)
    assert agent.status_line.startswith("HTTP/1.1 101")
    # RFC 6455 section 4.2.2: SHA-1 of the key and the fixed GUID, base64.
    expected = hashlib.sha1((agent.key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode())
    assert agent.headers["sec-websocket-accept"] == base64.b64encode(expected.digest()).decode()
    assert agent.headers["sec-websocket-protocol"] == studio_agent_link.PROTOCOL
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    assert task["taskId"] == run["id"] and "redelivered" not in task
    assert task["task"]["text"] == "Triage claim 42"
    assert task["task"]["canPromptUser"] is False
    events = [
        {"kind": "model_started", "model": "claude-sonnet"},
        {
            "kind": "model_finished",
            "model": "claude-sonnet",
            "pricingKey": "anthropic/claude-sonnet",
            "usage": {"input": 950, "output": 40, "cachedInput": 850, "cacheWrite": 50},
        },
        {"kind": "tool_started", "callId": "c1", "name": "lookup_policy", "args": {"id": 7}},
        {"kind": "tool_finished", "callId": "c1", "name": "lookup_policy", "result": "ok"},
        {"kind": "progress", "text": "Checking the policy"},
        {"kind": "text", "text": "Streaming "},
    ]
    for event in events:
        agent.send({"type": "event", "taskId": task["taskId"], "event": event})
    agent.send(
        {"type": "result", "taskId": task["taskId"], "state": "completed", "text": "Covered"}
    )
    agent.send({"type": "ack", "delivery": task["delivery"]})
    finished = wait(studio, run["id"], "completed", "failed")
    assert finished["status"] == "completed", finished
    assert finished["output"] == "Covered"
    [usage] = [
        r for r in studio.records("invocation-traces", limit=None) if r["run_id"] == run["id"]
    ]
    assert usage["provider"] == "agent-link" and usage["model"] == "anthropic/claude-sonnet"
    assert usage["usage"]["prompt_tokens"] == 950 and usage["usage"]["completion_tokens"] == 40
    [tool] = [r for r in studio.records("tool-traces", limit=None) if r["run_id"] == run["id"]]
    assert tool["tool"] == "lookup_policy" and tool["ok"] is True
    kinds = [
        e["kind"]
        for e in studio.records("execution-events", limit=None)
        if e["run_id"] == run["id"]
    ]
    assert {"invocation", "tool", "progress"} <= set(kinds)
    card = studio.external.discover(record["id"], None)
    assert card["transport"] == "link" and card["connected"] and card["name"] == "Claims"
    agent.close()


def test_link_refuses_bad_credentials_and_unknown_subprotocols(link, monkeypatch):
    _, _, port = link
    assert Client(port, token="wrong-token-value-1234").status == 401
    assert Client(port, name="someone-else").status == 401
    refused = Client(port, protocol="other.v1")
    assert refused.status == 101 and refused.recv() == {"type": "_close", "code": 4400}
    monkeypatch.setenv(studio_agent_link.COMPAT_PROTOCOLS_ENV, "compat-placeholder.v9")
    monkeypatch.setenv(studio_agent_link.COMPAT_HEADERS_ENV, "X-Compat-Agent")
    compat = Client(port, protocol="compat-placeholder.v9", header="X-Compat-Agent")
    assert compat.headers["sec-websocket-protocol"] == "compat-placeholder.v9"
    assert compat.recv()["type"] == "welcome"
    compat.close()


def test_task_left_unanswered_by_a_dropped_connection_is_delivered_again(link):
    studio, record, port = link
    first = Client(port)
    first.ready()
    run = start(studio, record)
    assert first.until("task")["taskId"] == run["id"]
    first.close()
    second = Client(port)
    second.ready()
    again = second.until("task")
    assert again["taskId"] == run["id"] and again["redelivered"] is True
    second.send(
        {"type": "result", "taskId": run["id"], "state": "failed", "error": {"message": "x"}}
    )
    assert "Linked agent failed" in wait(studio, run["id"], "failed")["error"]
    second.close()


def test_cancelling_the_run_sends_cancel_and_frames_for_other_tasks_are_refused(link):
    studio, record, port = link
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    agent.send({"type": "event", "taskId": "not-mine", "event": {"kind": "progress", "text": "x"}})
    assert agent.until("error")["code"] == "unknown_task"
    studio.cancel_run(run["id"])
    assert agent.until("cancel") == {"type": "cancel", "taskId": task["taskId"]}
    wait(studio, run["id"], "cancelled")
    agent.close()


def test_task_fails_clearly_when_no_agent_is_connected(link, monkeypatch):
    studio, record, port = link
    agent = Client(port)
    agent.ready()  # Describe once so the card exists, then go away.
    agent.close()
    monkeypatch.setattr(studio_agent_link, "CONNECT_WAIT_SECONDS", 0.2)
    run = start(studio, record)
    assert "not connected" in wait(studio, run["id"], "failed")["error"]
