from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nexus.connectors.run_as import run_as_authority
from nexus.connectors.run_as_grants import GRANTS_DB_ENV, reset_default_grant_store
from nexus.core.models import AgentResult
from nexus.core.studio import StudioService
from nexus.studio import make_studio_handler

TOKEN = "test-unified-mcp-token-with-32-characters"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


@pytest.fixture
def isolated_grants_db(tmp_path, monkeypatch):
    db_path = tmp_path / "grants.sqlite"
    monkeypatch.setenv(GRANTS_DB_ENV, str(db_path))
    reset_default_grant_store()
    old_grants = run_as_authority._grants
    run_as_authority._grants = None
    try:
        yield db_path
    finally:
        run_as_authority._grants = old_grants
        reset_default_grant_store()


@pytest.fixture
def mcp_server(tmp_path, monkeypatch, isolated_grants_db):
    class _Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            return AgentResult(success=True, output="Unified answer")

    monkeypatch.setenv("NEXUS_STUDIO_MCP_TOKEN", TOKEN)
    studio = StudioService(tmp_path, provider_factory=lambda _name: _Provider())
    agent = studio.save_definition(
        "agents",
        {"name": "Unified Agent", "instructions": "Help", "provider": "codex"},
    )
    handler = make_studio_handler(studio, "test-csrf")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/api/mcp", studio, agent
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _rpc(
    url,
    method,
    params=None,
    *,
    token=TOKEN,
    traceparent=TRACEPARENT,
    req_id=1,
    extra_headers=None,
):
    body = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if traceparent:
        headers["traceparent"] = traceparent
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _raw_request(url, method, *, headers=None):
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")


def _call_tool(url, name, arguments=None, **kwargs):
    status, data = _rpc(url, "tools/call", {"name": name, "arguments": arguments or {}}, **kwargs)
    assert status == 200
    return data["result"]


def test_unified_mcp_requires_valid_bearer(mcp_server):
    url, _studio, _agent = mcp_server
    status, _ = _rpc(url, "ping", token=None)
    assert status == 401
    status, _ = _rpc(url, "ping", token="wrong-token")
    assert status == 401


def test_unified_mcp_initialize_ping_and_tools_list(mcp_server):
    url, _studio, _agent = mcp_server
    status, init = _rpc(url, "initialize")
    assert status == 200
    assert init["result"]["serverInfo"]["name"] == "nexus-arc-studio"

    status, ping = _rpc(url, "ping")
    assert status == 200 and ping["result"] == {}

    status, listed = _rpc(url, "tools/list")
    assert status == 200
    names = {tool["name"] for tool in listed["result"]["tools"]}
    for expected in {
        "studio_status",
        "list_catalog",
        "get_catalog_item",
        "list_runs",
        "get_run",
        "start_run",
        "cancel_run",
        "entrypoint_submit_task",
        "entrypoint_get_task",
        "entrypoint_cancel_task",
        "entrypoint_provide_input",
        "list_evaluation_reports",
        "get_evaluation_report",
        "list_linked_agents",
        "list_run_as_grants",
        "create_run_as_grant",
        "revoke_run_as_grant",
        "linkedin_auth_status",
        "linkedin_publish",
    }:
        assert expected in names


def test_unified_mcp_status_catalog_runs_and_trace_propagation(mcp_server):
    url, _studio, agent = mcp_server

    status_res = _call_tool(url, "studio_status")
    assert status_res["isError"] is False
    sc = status_res["structuredContent"]
    assert sc["trace_id"] == TRACE_ID
    assert sc["counts"]["agents"] == 1
    assert "run_as_mode" in sc

    cat = _call_tool(url, "list_catalog", {"kind": "agents"})
    assert cat["isError"] is False
    assert [a["id"] for a in cat["structuredContent"]["items"]] == [agent["id"]]

    item = _call_tool(url, "get_catalog_item", {"kind": "agents", "id": agent["id"]})
    assert item["isError"] is False
    assert item["structuredContent"]["id"] == agent["id"]

    started = _call_tool(
        url,
        "start_run",
        {"target_kind": "agent", "target_id": agent["id"], "task": "Say hi"},
    )
    assert started["isError"] is False
    run_id = started["structuredContent"]["id"]
    assert started["structuredContent"]["trace_id"] == TRACE_ID

    fetched = _call_tool(url, "get_run", {"run_id": run_id})
    assert fetched["isError"] is False
    assert fetched["structuredContent"]["trace_id"] == TRACE_ID

    runs = _call_tool(url, "list_runs", {"limit": 10})
    assert runs["isError"] is False
    assert any(r["id"] == run_id for r in runs["structuredContent"]["items"])

    _call_tool(url, "cancel_run", {"run_id": run_id})


def test_unified_mcp_grants_linkedin_evals_and_linked_agents(mcp_server):
    url, _studio, _agent = mcp_server

    created = _call_tool(
        url,
        "create_run_as_grant",
        {
            "grantor": "owner-1",
            "grantee": "agent-1",
            "scopes": ["linkedin.connection.use"],
            "ttl_seconds": 300,
        },
    )
    assert created["isError"] is False
    grant_id = created["structuredContent"]["grant"]["grant_id"]

    listed = _call_tool(url, "list_run_as_grants", {"grantor": "owner-1"})
    assert [g["grant_id"] for g in listed["structuredContent"]["grants"]] == [grant_id]

    revoked = _call_tool(url, "revoke_run_as_grant", {"grant_id": grant_id})
    assert revoked["structuredContent"]["revoked"] is True

    pub = _call_tool(
        url,
        "linkedin_publish",
        {"content": "Hello", "campaign_id": "camp-1", "nexus_id": "owner-1", "dry_run": True},
    )
    assert pub["isError"] is False
    assert pub["structuredContent"]["ok"] is True
    assert pub["structuredContent"]["dry_run"] is True

    evals = _call_tool(url, "list_evaluation_reports")
    assert evals["isError"] is False
    assert isinstance(evals["structuredContent"]["items"], list)

    linked = _call_tool(url, "list_linked_agents")
    assert linked["isError"] is False
    assert isinstance(linked["structuredContent"]["items"], list)

    # Agent memory tools
    put_res = _call_tool(
        url, "agent_memory_put", {"agent_id": "a1", "key": "pref", "value": "concise"}
    )
    assert put_res["isError"] is False
    assert put_res["structuredContent"]["size_bytes"] == 7
    got_res = _call_tool(url, "agent_memory_get", {"agent_id": "a1", "key": "pref"})
    assert got_res["structuredContent"]["entry"]["value"] == "concise"
    usage_res = _call_tool(url, "agent_memory_usage", {"agent_id": "a1"})
    assert usage_res["structuredContent"]["entries"] == 1
    audit_res = _call_tool(url, "agent_memory_audit", {"agent_id": "a1"})
    assert audit_res["structuredContent"]["items"][0]["action"] == "put"

    # Volume tools
    assert _call_tool(url, "create_volume", {"name": "v1"})["isError"] is False
    assert _call_tool(url, "create_volume", {"name": "v2"})["isError"] is False
    assert (
        _call_tool(url, "volume_write_file", {"volume": "v1", "path": "a.txt", "content": "hi"})[
            "isError"
        ]
        is False
    )
    assert (
        _call_tool(
            url,
            "volume_copy_file",
            {"src_volume": "v1", "src_path": "a.txt", "dst_volume": "v2", "dst_path": "b.txt"},
        )["isError"]
        is False
    )
    assert _call_tool(url, "volume_read_file", {"volume": "v2", "path": "b.txt"})[
        "structuredContent"
    ]["content"] == "hi"
    assert {v["name"] for v in _call_tool(url, "list_volumes")["structuredContent"]["items"]} == {
        "v1",
        "v2",
    }

    # Guardrails & cancel status tools
    guard = _call_tool(url, "guardrails_status")
    assert guard["isError"] is False and guard["structuredContent"]["max_wall_seconds"] > 0
    cancel = _call_tool(url, "get_cancel_status", {"run_id": "nonexistent"})
    assert cancel["isError"] is False and cancel["structuredContent"]["cancellation"] is None


def test_unified_mcp_sessions_sse_resources_prompts_and_authoring(mcp_server):
    import base64

    url, _studio, _agent = mcp_server

    # Initialize returns Mcp-Session-Id and advertises tools/resources/prompts
    req = urllib.request.Request(
        url,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert resp.status == 200
        session_id = resp.headers.get("Mcp-Session-Id")
        init_data = json.loads(resp.read().decode("utf-8"))
    assert session_id
    caps = init_data["result"]["capabilities"]
    assert {"tools", "resources", "prompts"}.issubset(caps)

    # GET without Accept: text/event-stream -> 405
    status, _hdrs, _body = _raw_request(url, "GET", headers={"Authorization": f"Bearer {TOKEN}"})
    assert status == 405

    # GET with Accept: text/event-stream -> 200 SSE
    status, hdrs, body = _raw_request(
        url,
        "GET",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "text/event-stream",
            "Mcp-Session-Id": session_id,
            "X-MCP-SSE-Once": "1",
        },
    )
    assert status == 200
    assert "text/event-stream" in hdrs.get("Content-Type", "")
    assert ": connected" in body

    # Catalog authoring tools
    saved_agent = _call_tool(
        url,
        "save_agent",
        {"name": "Authored Agent", "instructions": "Be brief", "provider": "codex"},
    )
    assert saved_agent["isError"] is False
    assert saved_agent["structuredContent"]["id"]

    encoded = base64.b64encode(b"artifact body").decode("ascii")
    saved_art = _call_tool(
        url,
        "save_catalog_item",
        {
            "kind": "artifacts",
            "name": "Doc Artifact",
            "data": {"filename": "doc.txt", "content_base64": encoded},
        },
    )
    assert saved_art["isError"] is False
    art_id = saved_art["structuredContent"]["id"]

    saved_prompt = _call_tool(
        url,
        "save_catalog_item",
        {
            "kind": "prompts",
            "name": "Greet",
            "data": {"content": "Hello {{ who }}!", "variables": {"who": ""}},
        },
    )
    assert saved_prompt["isError"] is False
    prompt_id = saved_prompt["structuredContent"]["id"]

    # Volume resource setup
    assert _call_tool(url, "create_volume", {"name": "resvol"})["isError"] is False
    assert (
        _call_tool(
            url,
            "volume_write_file",
            {"volume": "resvol", "path": "note.txt", "content": "volume text"},
        )["isError"]
        is False
    )

    # resources/list & resources/read
    status, res_list = _rpc(url, "resources/list")
    assert status == 200
    uris = {r["uri"] for r in res_list["result"]["resources"]}
    assert f"studio://artifacts/{art_id}" in uris
    assert "studio://volumes/resvol/note.txt" in uris

    status, art_read = _rpc(url, "resources/read", {"uri": f"studio://artifacts/{art_id}"})
    assert status == 200
    assert art_read["result"]["contents"][0]["text"] == "artifact body"

    status, vol_read = _rpc(url, "resources/read", {"uri": "studio://volumes/resvol/note.txt"})
    assert status == 200
    assert vol_read["result"]["contents"][0]["text"] == "volume text"

    # prompts/list & prompts/get with substitution
    status, pr_list = _rpc(url, "prompts/list")
    assert status == 200
    assert any(p["name"] == prompt_id for p in pr_list["result"]["prompts"])

    status, pr_get = _rpc(url, "prompts/get", {"name": prompt_id, "arguments": {"who": "Ada"}})
    assert status == 200
    assert pr_get["result"]["messages"][0]["content"]["text"] == "Hello Ada!"

    # Archive catalog item
    archived = _call_tool(url, "archive_catalog_item", {"kind": "prompts", "id": prompt_id})
    assert archived["isError"] is False

    # DELETE closes session; subsequent POST with closed Mcp-Session-Id -> 404
    status, _hdrs, _body = _raw_request(
        url,
        "DELETE",
        headers={"Authorization": f"Bearer {TOKEN}", "Mcp-Session-Id": session_id},
    )
    assert status == 200
    status, _err = _rpc(url, "ping", extra_headers={"Mcp-Session-Id": session_id})
    assert status == 404


def test_unified_mcp_a2a_targets_and_multiturn_context_id(tmp_path, monkeypatch, isolated_grants_db):
    import time

    calls = []

    class _Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            calls.append(context.prompt)
            return AgentResult(success=True, output=f"mcp-reply-{len(calls)}")

    monkeypatch.setenv("NEXUS_STUDIO_MCP_TOKEN", TOKEN)
    studio = StudioService(tmp_path, provider_factory=lambda _name: _Provider())
    hidden_agent = studio.save_definition(
        "agents", {"name": "Hidden Agent", "instructions": "Private", "provider": "codex"}
    )
    exposed_agent = studio.save_definition(
        "agents",
        {
            "name": "Exposed Agent",
            "instructions": "Chat",
            "provider": "codex",
            "a2a_exposed": True,
        },
    )
    exposed_wf = studio.save_definition(
        "workflows",
        {
            "name": "Exposed Flow",
            "a2a_exposed": True,
            "graph": {
                "version": 2,
                "nodes": [
                    {
                        "id": "wc",
                        "kind": "tool",
                        "tool_id": "text:wordcount",
                        "kwargs": {"text": {"ref": "input"}},
                    }
                ],
                "output_mapping": {"ref": "nodes.wc"},
            },
        },
    )
    handler = make_studio_handler(studio, "test-csrf")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/mcp"
    try:
        # a2a_list_targets returns only exposed agents & workflows
        all_targets = _call_tool(url, "a2a_list_targets")
        assert all_targets["isError"] is False
        assert {i["id"] for i in all_targets["structuredContent"]["items"]} == {
            exposed_agent["id"],
            exposed_wf["id"],
        }
        only_agents = _call_tool(url, "a2a_list_targets", {"target_kind": "agent"})
        assert [i["id"] for i in only_agents["structuredContent"]["items"]] == [
            exposed_agent["id"]
        ]

        # Unexposed agent is refused
        denied = _call_tool(
            url,
            "a2a_send_message",
            {
                "target_kind": "agent",
                "target_id": hidden_agent["id"],
                "task": "nope",
                "request_id": "deny-1",
            },
        )
        assert denied["isError"] is True

        # Multi-turn chat via a2a_send_message + context_id + history_length
        t1 = _call_tool(
            url,
            "a2a_send_message",
            {
                "target_kind": "agent",
                "target_id": exposed_agent["id"],
                "task": "Remember keyword orchid",
                "request_id": "req-1",
                "context_id": "mcp-conv-1",
                "blocking": True,
            },
        )
        assert t1["isError"] is False
        assert t1["structuredContent"]["status"]["state"] == "TASK_STATE_COMPLETED"

        t2 = _call_tool(
            url,
            "a2a_send_message",
            {
                "target_kind": "agent",
                "target_id": exposed_agent["id"],
                "task": "What was the keyword?",
                "request_id": "req-2",
                "context_id": "mcp-conv-1",
                "blocking": True,
            },
        )
        assert t2["isError"] is False
        assert "Conversation so far:" in calls[1]
        assert "Remember keyword orchid" in calls[1]
        assert "mcp-reply-1" in calls[1]

        fetched = _call_tool(
            url,
            "a2a_get_task",
            {
                "target_kind": "agent",
                "target_id": exposed_agent["id"],
                "task_id": t2["structuredContent"]["id"],
                "history_length": 4,
            },
        )
        assert fetched["isError"] is False
        history = fetched["structuredContent"]["history"]
        assert len(history) == 4
        assert history[0]["parts"][0]["text"] == "Remember keyword orchid"
        assert history[1]["parts"][0]["text"] == "mcp-reply-1"
        assert history[2]["parts"][0]["text"] == "What was the keyword?"
        assert history[3]["parts"][0]["text"] == "mcp-reply-2"

        # start_run with context_id also preserves multi-turn history
        def _wait(run_id):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                cur = studio.run(run_id)
                if cur["status"] not in {"queued", "running"}:
                    return cur
                time.sleep(0.01)
            pytest.fail("run did not finish")

        s1 = _call_tool(
            url,
            "start_run",
            {
                "target_kind": "agent",
                "target_id": exposed_agent["id"],
                "task": "Start run secret maple",
                "context_id": "sr-conv-1",
            },
        )
        assert s1["isError"] is False
        assert _wait(s1["structuredContent"]["id"])["status"] == "completed"

        s2 = _call_tool(
            url,
            "start_run",
            {
                "target_kind": "agent",
                "target_id": exposed_agent["id"],
                "task": "Repeat the secret",
                "context_id": "sr-conv-1",
            },
        )
        assert s2["isError"] is False
        assert _wait(s2["structuredContent"]["id"])["status"] == "completed"
        assert "Start run secret maple" in calls[3]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        studio.close()
