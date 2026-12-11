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
        assert self.recv()["type"] == "peers"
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
    assert task["task"]["canPromptUser"] is True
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


def ask(agent, task_id, rid, **prompt):
    agent.send({"type": "prompt", "taskId": task_id, "requestId": rid, **prompt})


def answer(studio, run_id, values):
    # The shared entry the run input form, messaging and A2A continuations use.
    return studio.graph.structured.resume_input(run_id, values)


def test_approval_prompt_waits_for_the_user_and_returns_the_decision(link):
    studio, record, port = link
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    ask(agent, task["taskId"], "approve-1", approval={"tool": "pay_claim", "args": {"amount": 900}})
    run = wait(studio, run["id"], "waiting")
    [item] = run["awaiting_input"]
    assert item["id"] == "approve-1" and item["schema"] == {"enum": ["approve", "deny"]}
    assert item["link_prompt"]["approval"] == {
        "tool": "pay_claim",
        "args": {"amount": 900},
        "message": "",
    }
    with pytest.raises(ValueError, match="approve or deny"):
        answer(studio, run["id"], {"approve-1": "maybe"})
    with pytest.raises(ValueError, match="no longer open"):
        answer(studio, run["id"], {"other": "approve"})
    run = answer(studio, run["id"], {"approve-1": "approve"})
    assert run["status"] == "running" and run["awaiting_input"] == []
    reply = agent.until("prompt_answer")
    assert reply == {
        "type": "prompt_answer",
        "taskId": task["taskId"],
        "requestId": "approve-1",
        "status": "answered",
        "approved": True,
    }
    agent.send({"type": "result", "taskId": task["taskId"], "state": "completed", "text": "Paid"})
    agent.send({"type": "ack", "delivery": task["delivery"]})
    assert wait(studio, run["id"], "completed")["output"] == "Paid"
    timeline = studio.execution.snapshot(run["id"], None)["timeline"]
    assert [e["status"] for e in timeline if e["kind"] == "input"] == ["waiting", "resolved"]
    agent.close()


def test_questions_take_one_answer_each(link):
    studio, record, port = link
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    questions = [
        {"question": "Which policy?", "header": "Policy", "options": [{"label": "Home"}]},
        {"question": "Notes?", "multiSelect": True},
    ]
    ask(agent, task["taskId"], "q-1", questions=questions, message="Need details")
    ask(agent, task["taskId"], "q-1", questions=questions)  # repeated: still one input
    run = wait(studio, run["id"], "waiting")
    [item] = run["awaiting_input"]
    assert item["schema"]["type"] == "array" and item["link_prompt"]["message"] == "Need details"
    assert item["link_prompt"]["questions"][1]["multiSelect"] is True
    with pytest.raises(ValueError, match="Give 2 answers"):
        answer(studio, run["id"], {"q-1": "Home"})
    answer(studio, run["id"], {"q-1": ["Home", "Hail on the roof"]})
    reply = agent.until("prompt_answer")
    assert reply["answers"] == ["Home", "Hail on the roof"] and "truncated" not in reply
    agent.send({"type": "result", "taskId": task["taskId"], "state": "completed", "text": "ok"})
    wait(studio, run["id"], "completed")
    agent.close()


def test_an_answer_given_while_the_agent_is_away_follows_the_redelivered_task(link):
    studio, record, port = link
    first = Client(port)
    first.ready()
    run = start(studio, record)
    task = first.until("task")
    ask(first, task["taskId"], "approve-2", approval={"tool": "pay_claim"})
    wait(studio, run["id"], "waiting")
    first.close()
    for _ in range(200):
        if not studio.external.link.connections:
            break
        time.sleep(0.01)
    answer(studio, run["id"], {"approve-2": "deny"})
    second = Client(port)
    second.ready()
    again = second.until("task")
    assert again["redelivered"] is True
    assert second.recv()["approved"] is False
    # Asking again after the reconnect gets the same answer.
    ask(second, again["taskId"], "approve-2", approval={"tool": "pay_claim"})
    assert second.until("prompt_answer")["approved"] is False
    second.send({"type": "result", "taskId": again["taskId"], "state": "completed", "text": "no"})
    wait(studio, run["id"], "completed")
    second.close()


def test_unanswered_prompt_times_out_and_bad_prompts_are_refused(link):
    studio, record, port = link
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    ask(agent, task["taskId"], "bad id", approval={"tool": "x"})
    refused = agent.until("error")
    assert refused["code"] == "bad_message" and refused["requestId"] == "bad id"
    ask(agent, task["taskId"], "both", approval={"tool": "x"}, questions=[{"question": "?"}])
    assert "exactly one" in agent.until("error")["message"]
    ask(agent, task["taskId"], "slow", approval={"tool": "x"}, timeoutSeconds=0.3)
    wait(studio, run["id"], "waiting")
    reply = agent.until("prompt_answer")
    assert reply["status"] == "timed_out" and reply["requestId"] == "slow"
    run = wait(studio, run["id"], "running")
    assert run["awaiting_input"] == []
    agent.send({"type": "result", "taskId": task["taskId"], "state": "completed", "text": "ok"})
    wait(studio, run["id"], "completed")
    agent.close()


def test_stopping_a_waiting_run_cancels_the_task_and_clears_its_prompt(link):
    studio, record, port = link
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    ask(agent, task["taskId"], "approve-3", approval={"tool": "pay_claim"})
    wait(studio, run["id"], "waiting")
    studio.cancel_run(run["id"])
    assert agent.until("cancel")["taskId"] == task["taskId"]
    for _ in range(200):
        if not studio.run(run["id"]).get("awaiting_input"):
            break
        time.sleep(0.01)
    run = studio.run(run["id"])
    assert run["status"] == "cancelled" and run["awaiting_input"] == []
    agent.close()


def write_agent(studio, identity, name):
    (studio.root / "agents").mkdir(exist_ok=True)
    (studio.root / "agents" / f"{identity}.yaml").write_text(
        f"metadata: {{name: {name}, description: Checks policy wording}}\n"
        "spec: {provider: codex, instructions: Review}\n",
        encoding="utf-8",
    )


def allow_peers(studio, record, peers):
    studio.catalog.save(
        "externalagents",
        {
            "id": record["id"],
            "name": record["name"],
            "revision": record["revision"],
            "data": {**record["data"], "peers": peers},
        },
    )


def test_peer_calls_run_allowed_workspace_agents_inside_the_linked_run(link, monkeypatch):
    from nexus.core.models import AgentResult

    studio, record, port = link
    write_agent(studio, "reviewer", "Reviewer")
    write_agent(studio, "payments", "Payments")
    allow_peers(studio, record, ["reviewer", "missing"])
    calls = []

    async def fake_invoke(payload, task, run_id):
        calls.append((payload, task, run_id))
        if task == "boom":
            raise RuntimeError("provider down")
        return AgentResult(success=True, output=f"reviewed: {task}")

    monkeypatch.setattr(studio, "_invoke", fake_invoke)
    agent = Client(port)
    assert agent.recv()["type"] == "welcome"
    peers = agent.recv()["peers"]
    assert peers == [
        {
            "name": "reviewer",
            "displayName": "Reviewer",
            "description": "Checks policy wording",
            "skills": [],
        }
    ]
    agent.send({"type": "describe", "agent": {"displayName": "Claims"}})
    agent.send({"type": "consume"})
    run = start(studio, record)
    task = agent.until("task")
    tid = task["taskId"]
    agent.send(
        {
            "type": "peer_call",
            "parentTaskId": tid,
            "subtaskId": "s1",
            "peer": "reviewer",
            "text": "Is hail covered?",
        }
    )
    result = agent.until("peer_result")
    assert result == {
        "type": "peer_result",
        "subtaskId": "s1",
        "state": "completed",
        "text": "reviewed: Is hail covered?",
    }
    assert calls[0][0] == {"requester_nexus_id": None, "agent_id": "reviewer"}
    assert calls[0][2] == run["id"]
    agent.send(
        {
            "type": "peer_call",
            "parentTaskId": tid,
            "subtaskId": "s2",
            "peer": "payments",
            "text": "pay",
        }
    )
    refused = agent.until("error")
    assert refused["code"] == "forbidden" and refused["ref"] == "s2"
    agent.send(
        {
            "type": "peer_call",
            "parentTaskId": tid,
            "subtaskId": "s3",
            "peer": "reviewer",
            "text": "boom",
        }
    )
    failed = agent.until("peer_result")
    assert failed["state"] == "failed" and "provider down" in failed["text"]
    # Asking again with the same subtask gets the same answer, not a second call.
    agent.send(
        {
            "type": "peer_call",
            "parentTaskId": tid,
            "subtaskId": "s1",
            "peer": "reviewer",
            "text": "Is hail covered?",
        }
    )
    assert agent.until("peer_result")["subtaskId"] == "s1" and len(calls) == 2
    agent.send({"type": "result", "taskId": tid, "state": "completed", "text": "done"})
    wait(studio, run["id"], "completed")
    timeline = studio.execution.snapshot(run["id"], None)["timeline"]
    assert [(e["kind"], e.get("status")) for e in timeline if e["kind"] == "delegation"] == [
        ("delegation", "running"),
        ("delegation", "completed"),
        ("delegation", "running"),
        ("delegation", "failed"),
    ]
    agent.close()


def test_cancelling_a_peer_call_stops_the_peer(link, monkeypatch):
    import asyncio

    studio, record, port = link
    write_agent(studio, "reviewer", "Reviewer")
    allow_peers(studio, record, ["reviewer"])
    stopped = threading.Event()

    async def slow_invoke(payload, task, run_id):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.set()
            raise

    monkeypatch.setattr(studio, "_invoke", slow_invoke)
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    tid = agent.until("task")["taskId"]
    agent.send(
        {
            "type": "peer_call",
            "parentTaskId": tid,
            "subtaskId": "s1",
            "peer": "reviewer",
            "text": "slow",
        }
    )
    time.sleep(0.2)
    agent.send({"type": "peer_cancel", "subtaskId": "s1"})
    assert stopped.wait(5)
    assert agent.until("peer_result")["state"] == "canceled"
    agent.send({"type": "result", "taskId": tid, "state": "completed", "text": "done"})
    wait(studio, run["id"], "completed")
    agent.close()


def linked_workflow(studio, record, **node):
    return studio.save_definition(
        "workflows",
        {
            "name": "Claim flow",
            "graph": {
                "version": 2,
                "nodes": [
                    {
                        "id": "triage",
                        "kind": "agent",
                        "external_agent_id": record["id"],
                        "prompt": "Triage: {task}",
                        **node,
                    }
                ],
                "output_mapping": {"ref": "nodes.triage"},
            },
        },
    )


def test_workflow_agent_node_runs_a_linked_agent_and_takes_its_prompts(link):
    studio, record, port = link
    workflow = linked_workflow(studio, record)
    agent = Client(port)
    agent.ready()
    run = studio.start_run(
        {
            "kind": "workflow",
            "workflow_id": workflow["id"],
            "task": "claim 42",
            "workflow_input": {"claim": 42},
        }
    )
    task = agent.until("task")
    assert task["taskId"].startswith(run["id"] + "-") and task["task"]["traceId"] == run["id"]
    assert task["task"]["text"].startswith("Triage: ") and task["task"]["input"] == {"claim": 42}
    agent.send(
        {
            "type": "prompt",
            "taskId": task["taskId"],
            "requestId": "sev",
            "questions": [{"question": "Severity?"}],
        }
    )
    for _ in range(300):
        if studio.run(run["id"]).get("awaiting_input"):
            break
        time.sleep(0.01)
    waiting = studio.run(run["id"])
    # A workflow stays running: "waiting" would mark it paused for Stop and recovery.
    assert waiting["status"] == "running" and waiting["awaiting_input"][0]["id"] == "sev"
    answer(studio, run["id"], {"sev": "high"})
    assert agent.until("prompt_answer")["answers"] == ["high"]
    agent.send(
        {
            "type": "event",
            "taskId": task["taskId"],
            "event": {"kind": "text", "text": "streamed only"},
        }
    )
    agent.send(
        {
            "type": "result",
            "taskId": task["taskId"],
            "state": "completed",
            "text": "ignored",
            "data": {"severity": "high"},
        }
    )
    agent.send({"type": "ack", "delivery": task["delivery"]})
    done = wait(studio, run["id"], "completed")
    assert json.loads(done["output"]) == {"severity": "high"}
    assert done["awaiting_input"] == []
    agent.close()


def test_linked_agent_nodes_are_validated_and_fail_cleanly(link):
    studio, record, port = link
    with pytest.raises(ValueError, match="not both"):
        linked_workflow(studio, record, agent_id="reviewer")
    with pytest.raises(ValueError, match="do not retry"):
        linked_workflow(studio, record, retries=1)
    workflow = linked_workflow(studio, record)
    agent = Client(port)
    agent.ready()
    run = studio.start_run({"kind": "workflow", "workflow_id": workflow["id"], "task": "x"})
    task = agent.until("task")
    agent.send(
        {
            "type": "result",
            "taskId": task["taskId"],
            "state": "completed",
            "files": [{"name": "a.txt", "mimeType": "text/plain", "bytes": "YQ=="}],
        }
    )
    failed = wait(studio, run["id"], "failed")
    assert "takes text or data" in failed["error"]
    agent.close()


def serve(studio):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf-test"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_studio_restart_hands_the_open_task_back_with_its_held_answer_and_prompt(
    tmp_path, monkeypatch
):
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
    server = serve(studio)
    agent = Client(server.server_port)
    agent.ready()
    run = start(studio, record)
    task = agent.until("task")
    ask(agent, task["taskId"], "approve-1", approval={"tool": "pay_claim"})
    wait(studio, run["id"], "waiting")
    answer(studio, run["id"], {"approve-1": "approve"})
    assert agent.until("prompt_answer")["approved"] is True
    ask(agent, task["taskId"], "sev", questions=[{"question": "Severity?"}])
    for _ in range(300):
        if any(i["id"] == "sev" for i in studio.run(run["id"]).get("awaiting_input", [])):
            break
        time.sleep(0.01)
    studio.close()  # the agent is not told to cancel: it keeps the task
    server.shutdown()
    server.server_close()
    agent.close()
    assert studio.run(run["id"])["status"] == "interrupted"
    assert (studio.state / "link-tasks" / f"{run['id']}.json").exists()

    restarted = StudioService(tmp_path)
    server = serve(restarted)
    try:
        again = Client(server.server_port)
        again.ready()
        delivered = again.until("task")
        assert delivered["taskId"] == run["id"] and delivered["redelivered"] is True
        assert delivered["task"]["text"] == "Triage claim 42"
        assert again.recv()["approved"] is True  # the answer held before the restart
        waiting = wait(restarted, run["id"], "waiting")
        assert [i["id"] for i in waiting["awaiting_input"]] == ["sev"]
        answer(restarted, run["id"], {"sev": "low"})
        assert again.until("prompt_answer")["answers"] == ["low"]
        again.send({"type": "result", "taskId": run["id"], "state": "completed", "text": "Paid"})
        done = wait(restarted, run["id"], "completed", "failed")
        assert done["status"] == "completed" and done["output"] == "Paid"
        assert not (restarted.state / "link-tasks" / f"{run['id']}.json").exists()
        again.close()
    finally:
        server.shutdown()
        server.server_close()
        restarted.close()


def test_a_cancelled_run_leaves_nothing_to_hand_back(link):
    studio, record, port = link
    agent = Client(port)
    agent.ready()
    run = start(studio, record)
    agent.until("task")
    assert (studio.state / "link-tasks" / f"{run['id']}.json").exists()
    studio.cancel_run(run["id"])
    agent.until("cancel")
    wait(studio, run["id"], "cancelled")
    for _ in range(200):
        if not (studio.state / "link-tasks" / f"{run['id']}.json").exists():
            break
        time.sleep(0.01)
    assert not (studio.state / "link-tasks" / f"{run['id']}.json").exists()
    agent.close()


def test_peer_calls_reach_other_linked_agents(link):
    studio, record, port = link
    with pytest.raises(ValueError, match="itself"):
        allow_peers(studio, record, ["linked:claims-triage"])
    write_agent(studio, "billing", "Billing")
    with pytest.raises(ValueError, match="share a name"):
        allow_peers(studio, record, ["billing", "linked:billing"])
    studio.catalog.save(
        "externalagents",
        {
            "name": "Billing bot",
            "data": {
                "transport": "link",
                "agent": "billing-bot",
                "token_env": "LINK_TEST_TOKEN",
                "enabled": True,
            },
        },
    )
    allow_peers(studio, record, ["linked:billing-bot"])
    billing = Client(port, name="billing-bot")
    assert billing.recv()["type"] == "welcome"
    assert billing.recv()["type"] == "peers"
    billing.send(
        {
            "type": "describe",
            "agent": {
                "displayName": "Billing",
                "description": "Invoices",
                "skills": [{"id": "refund", "name": "Refund", "description": "Refunds"}],
            },
        }
    )
    billing.send({"type": "consume"})
    caller = Client(port)
    assert caller.recv()["type"] == "welcome"
    for _ in range(100):  # billing's describe is handled on its own thread
        peers = caller.recv()["peers"]
        if peers:
            break
        caller.close()
        time.sleep(0.02)
        caller = Client(port)
        assert caller.recv()["type"] == "welcome"
    assert peers == [
        {
            "name": "billing-bot",
            "displayName": "Billing",
            "description": "Invoices",
            "skills": [{"id": "refund", "name": "Refund", "description": "Refunds"}],
        }
    ]
    caller.send({"type": "describe", "agent": {"displayName": "Claims"}})
    caller.send({"type": "consume"})
    run = start(studio, record)
    tid = caller.until("task")["taskId"]
    caller.send(
        {
            "type": "peer_call",
            "parentTaskId": tid,
            "subtaskId": "s1",
            "peer": "billing-bot",
            "text": "Refund claim 42?",
        }
    )
    sub = billing.until("task")
    assert sub["taskId"].startswith(run["id"] + "-")
    assert sub["task"]["text"] == "Refund claim 42?"
    assert sub["task"]["callDepth"] == 1 and sub["task"]["calledBy"] == "claims-triage"
    billing.send(
        {"type": "result", "taskId": sub["taskId"], "state": "completed", "text": "Refunded"}
    )
    billing.send({"type": "ack", "delivery": sub["delivery"]})
    result = caller.until("peer_result")
    assert result == {
        "type": "peer_result",
        "subtaskId": "s1",
        "state": "completed",
        "text": "Refunded",
    }
    # Peer tasks are not saved for a restart; only the caller's own run is.
    saved = {p.stem for p in (studio.state / "link-tasks").glob("*.json")}
    assert saved == {run["id"]}
    caller.send({"type": "result", "taskId": tid, "state": "completed", "text": "done"})
    wait(studio, run["id"], "completed")
    billing.close()
    caller.close()
