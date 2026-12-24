"""Direct opt-in A2A routes, auto-created agent cards, directory discovery, and multi-turn chat."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nexus.core.models import AgentResult
from nexus.core.quick_build import QuickBuilder
from nexus.core.studio import StudioService
from nexus.core.studio_team import NexusTeamPolicy
from nexus.studio import make_studio_handler
from tests.test_studio_team import NexusIdentity


def _http(origin, path, *, body=None, method=None, headers=None):
    payload = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        origin + path,
        data=payload,
        method=method or ("POST" if payload is not None else "GET"),
        headers={
            "Content-Type": "application/a2a+json",
            "A2A-Version": "1.0",
            **(headers or {}),
        },
    )
    try:
        resp = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        ctype = resp.headers.get_content_type()
        data = raw if ctype == "text/event-stream" else (json.loads(raw) if raw else {})
        return resp.status, data, resp.headers


def _make_provider(calls, prefix="reply"):
    class Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            calls.append(context)
            return AgentResult(success=True, output=f"{prefix}-{len(calls)}")

    return Provider


def _wordcount_workflow(studio, name="Counter", *, a2a_exposed=False):
    payload = {
        "name": name,
        "graph": {
            "version": 2,
            "nodes": [
                {
                    "id": "words",
                    "kind": "tool",
                    "tool_id": "text:wordcount",
                    "kwargs": {"text": {"ref": "input"}},
                }
            ],
            "output_mapping": {"ref": "nodes.words"},
        },
    }
    if a2a_exposed:
        payload["a2a_exposed"] = True
    return studio.save_definition("workflows", payload)


def test_new_agent_and_quick_build_auto_create_agent_card_with_exposure_off(tmp_path):
    studio = StudioService(tmp_path)
    try:
        agent = studio.save_definition(
            "agents",
            {
                "name": "Planner",
                "description": "Plans software work",
                "instructions": "Break requests into steps",
            },
        )
        spec = agent["document"]["spec"]
        assert spec.get("a2a_exposed") is None
        card = spec["agent_card"]
        assert card["description"] == "Plans software work"
        assert card["version"] == "1.0.0"
        assert card["skills"][0]["id"] == agent["id"]
        assert card["skills"][0]["name"] == "Planner"

        docs = QuickBuilder.documents(
            {
                "agents": [
                    {
                        "id": "qb-reviewer",
                        "name": "QB Reviewer",
                        "description": "Reviews PRs",
                        "instructions": "Inspect diffs",
                        "provider": "codex",
                        "model": "",
                    }
                ],
                "workflow": None,
            }
        )
        qb_spec = docs[0][2]["spec"]
        assert qb_spec.get("a2a_exposed") is None
        assert qb_spec["agent_card"]["description"] == "Reviews PRs"
        assert qb_spec["agent_card"]["skills"][0]["id"] == "qb-reviewer"
    finally:
        studio.close()


def test_enabling_a2a_on_legacy_agent_without_card_auto_populates_card(tmp_path):
    studio = StudioService(tmp_path)
    try:
        agent = studio.save_definition(
            "agents",
            {"name": "Legacy", "description": "Old specialist", "instructions": "Help"},
        )
        # Simulate pre-existing YAML file without agent_card
        yaml_path = studio.root / "agents" / f"{agent['id']}.yaml"
        doc = agent["document"]
        doc["spec"].pop("agent_card", None)
        import yaml

        yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        current = next(a for a in studio.definitions("agents") if a["id"] == agent["id"])
        assert "agent_card" not in current["document"]["spec"]

        updated = studio.update_definition(
            "agents",
            agent["id"],
            {
                "name": "Legacy",
                "description": "Old specialist",
                "instructions": "Help",
                "provider": "codex",
                "a2a_exposed": True,
                "revision": current["revision"],
            },
        )
        spec = updated["document"]["spec"]
        assert spec["a2a_exposed"] is True
        assert spec["agent_card"]["description"] == "Old specialist"
        assert spec["agent_card"]["skills"][0]["id"] == agent["id"]
    finally:
        studio.close()


def test_opt_in_exposure_and_directory_discovery_for_agents_and_workflows(tmp_path):
    calls = []
    studio = StudioService(tmp_path, provider_factory=lambda _n: _make_provider(calls)())
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        hidden_agent = studio.save_definition(
            "agents", {"name": "Hidden Agent", "instructions": "Stay private"}
        )
        public_agent = studio.save_definition(
            "agents",
            {
                "name": "Public Agent",
                "description": "Visible via A2A",
                "instructions": "Answer questions",
                "a2a_exposed": True,
            },
        )
        hidden_wf = _wordcount_workflow(studio, "Hidden Flow", a2a_exposed=False)
        public_wf = _wordcount_workflow(studio, "Public Flow", a2a_exposed=True)

        # Hidden agent/workflow return 403 on card, JSON-RPC, and REST
        assert _http(origin, f"/api/a2a/agents/{hidden_agent['id']}/agent-card.json")[0] == 403
        assert _http(
            origin,
            f"/api/a2a/agents/{hidden_agent['id']}",
            body={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {"role": "ROLE_USER", "messageId": "h1", "parts": [{"text": "hi"}]}}},
        )[0] == 403
        assert _http(
            origin,
            f"/api/a2a/workflows/{hidden_wf['id']}/rest/message:send",
            body={"message": {"role": "ROLE_USER", "messageId": "hw1", "parts": [{"text": "one two"}]}},
        )[0] == 403
        assert _http(origin, f"/api/a2a/workflows/{hidden_wf['id']}/agent-card.json")[0] == 403

        # Directories contain only exposed targets
        st, agent_dir, _ = _http(origin, "/api/a2a/agents")
        assert st == 200
        assert [i["id"] for i in agent_dir["items"]] == [public_agent["id"]]
        assert agent_dir["items"][0]["card_url"].endswith(f"/api/a2a/agents/{public_agent['id']}/agent-card.json")

        st, wf_dir, _ = _http(origin, "/api/a2a/workflows")
        assert st == 200
        assert [i["id"] for i in wf_dir["items"]] == [public_wf["id"]]

        # Cards work for both A2A 1.0 and 0.3 and point to direct routes
        st, card10, _ = _http(origin, f"/api/a2a/agents/{public_agent['id']}/agent-card.json", headers={"A2A-Version": "1.0"})
        assert st == 200
        assert card10["supportedInterfaces"][0]["url"] == f"{origin}/api/a2a/agents/{public_agent['id']}"
        assert card10["supportedInterfaces"][1]["url"] == f"{origin}/api/a2a/agents/{public_agent['id']}/rest"

        st, card03, _ = _http(origin, f"/api/a2a/agents/{public_agent['id']}/agent-card.json", headers={"A2A-Version": "0.3"})
        assert st == 200
        assert card03["url"] == f"{origin}/api/a2a/agents/{public_agent['id']}"
        assert card03["protocolVersion"] == "0.3.0"

        st, wf_card, _ = _http(origin, f"/api/a2a/workflows/{public_wf['id']}/agent-card.json", headers={"A2A-Version": "1.0"})
        assert st == 200
        assert wf_card["supportedInterfaces"][0]["url"] == f"{origin}/api/a2a/workflows/{public_wf['id']}"
        assert wf_card["skills"][0]["tags"] == ["workflow"]
    finally:
        server.shutdown()
        server.server_close()
        studio.close()


@pytest.mark.parametrize("backend", ["files", "sqlite"])
def test_direct_agent_multiturn_context_id_history_and_isolation(tmp_path, backend):
    calls = []
    options = (
        None
        if backend == "files"
        else {
            "url": "sqlite:///" + str(tmp_path / "state.sqlite"),
            "namespace": "a2a-direct",
            "workers": 1,
        }
    )
    studio = StudioService(
        tmp_path / "workspace",
        state_options=options,
        provider_factory=lambda _n: _make_provider(calls, prefix="assistant-reply")(),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        agent = studio.save_definition(
            "agents",
            {"name": "Chatter", "instructions": "Be concise", "a2a_exposed": True},
        )
        base = f"/api/a2a/agents/{agent['id']}"

        # Turn 1 via REST 1.0
        st, t1, _ = _http(
            origin,
            base + "/rest/message:send",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "m-1",
                    "contextId": "conv-1",
                    "parts": [{"text": "First secret alpha"}],
                }
            },
        )
        assert st == 200 and t1["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        assert "Conversation so far:" not in calls[0].prompt

        # Turn 2 with same contextId via JSON-RPC sees Turn 1 user + assistant messages
        st, rpc2, _ = _http(
            origin,
            base,
            body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "SendMessage",
                "params": {
                    "message": {
                        "role": "ROLE_USER",
                        "messageId": "m-2",
                        "contextId": "conv-1",
                        "parts": [{"text": "What was the secret?"}],
                    }
                },
            },
        )
        assert st == 200
        t2 = rpc2["result"]["task"]
        assert t2["status"]["state"] == "TASK_STATE_COMPLETED"
        assert "Conversation so far:" in calls[1].prompt
        assert "First secret alpha" in calls[1].prompt
        assert "assistant-reply-1" in calls[1].prompt

        # Separate contextId is isolated
        st, t_other, _ = _http(
            origin,
            base + "/rest/message:send",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "m-other",
                    "contextId": "conv-2",
                    "parts": [{"text": "Fresh chat"}],
                }
            },
        )
        assert st == 200 and t_other["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        assert "First secret alpha" not in calls[2].prompt

        # historyLength returns multi-turn history
        st, fetched, _ = _http(origin, base + f"/rest/tasks/{t2['id']}?historyLength=4")
        assert st == 200
        assert len(fetched["history"]) == 4
        assert fetched["history"][0]["parts"][0]["text"] == "First secret alpha"
        assert fetched["history"][1]["parts"][0]["text"] == "assistant-reply-1"
        assert fetched["history"][2]["parts"][0]["text"] == "What was the secret?"
        assert fetched["history"][3]["parts"][0]["text"] == "assistant-reply-2"
    finally:
        server.shutdown()
        server.server_close()
        studio.close()


def test_direct_workflow_execution_jsonrpc_rest_and_sse(tmp_path):
    studio = StudioService(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        wf = _wordcount_workflow(studio, "Words", a2a_exposed=True)
        base = f"/api/a2a/workflows/{wf['id']}"

        st, res, _ = _http(
            origin,
            base + "/rest/message:send",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "wf-1",
                    "parts": [{"text": "one two three four"}],
                }
            },
        )
        assert st == 200
        assert res["task"]["artifacts"][0]["parts"][0]["text"] == "4"

        st, rpc, _ = _http(
            origin,
            base,
            body={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "SendMessage",
                "params": {
                    "message": {
                        "role": "ROLE_USER",
                        "messageId": "wf-2",
                        "parts": [{"text": "alpha beta"}],
                    }
                },
            },
        )
        assert st == 200
        assert rpc["result"]["task"]["artifacts"][0]["parts"][0]["text"] == "2"

        st, sse, headers = _http(
            origin,
            base + "/rest/message:stream",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "wf-3",
                    "parts": [{"text": "a b c"}],
                }
            },
        )
        assert st == 200
        assert headers.get_content_type() == "text/event-stream"
        assert "data:" in sse
        assert "TASK_STATE_COMPLETED" in sse
    finally:
        server.shutdown()
        server.server_close()
        studio.close()


def test_team_mode_api_token_roles_revocation_and_unexpose(tmp_path):
    manager = NexusIdentity()
    policy = NexusTeamPolicy(
        project_key="sample",
        public_url="https://studio.example.test",
        login_url="https://studio.example.test/login?next=/",
        bindings={"owner": "owner", "viewer": "viewer"},
        manager=manager,
        environment_resolver=lambda _id: ({"OPENAI_API_KEY": "key"}, None),
    )
    calls = []
    policy.provider = lambda _n, _p, builder=False: _make_provider(calls, prefix="team-reply")()
    studio = StudioService(
        tmp_path / "project", team_policy=policy, state_dir=tmp_path / "private-state"
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf-root"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        agent = studio.save_definition(
            "agents",
            {"name": "House Agent", "provider": "codex", "instructions": "Assist", "a2a_exposed": True},
        )
        owner_actor = {"nexus_id": "owner", "role": "owner"}
        viewer_tok = studio.api_tokens.create({"name": "ro", "role": "viewer"}, owner_actor)
        op_tok = studio.api_tokens.create({"name": "rw", "role": "operator"}, owner_actor)
        base_headers = {"Host": "studio.example.test", "Origin": "https://studio.example.test"}
        path = f"/api/a2a/agents/{agent['id']}"

        # Unauthenticated -> 403
        assert _http(origin, path + "/agent-card.json", headers=base_headers)[0] == 403
        assert _http(origin, "/api/a2a/agents", headers=base_headers)[0] == 403

        # Viewer token can read directory and card, but cannot execute SendMessage
        vh = {**base_headers, "Authorization": f"Bearer {viewer_tok['token']}"}
        assert _http(origin, "/api/a2a/agents", headers=vh)[0] == 200
        assert _http(origin, path + "/agent-card.json", headers=vh)[0] == 200
        assert _http(
            origin,
            path,
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "SendMessage",
                "params": {"message": {"role": "ROLE_USER", "messageId": "v1", "parts": [{"text": "nope"}]}},
            },
            headers=vh,
        )[0] == 403

        # Operator token can chat multi-turn and records api_token_id
        oh = {**base_headers, "Authorization": f"Bearer {op_tok['token']}"}
        st, r1, _ = _http(
            origin,
            path + "/rest/message:send",
            body={"message": {"role": "ROLE_USER", "messageId": "o1", "contextId": "team-c1", "parts": [{"text": "Remember blue"}]}},
            headers=oh,
        )
        assert st == 200 and r1["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        run_id = r1["task"]["id"]
        assert studio.run(run_id)["api_token_id"] == op_tok["id"]

        st, r2, _ = _http(
            origin,
            path + "/rest/message:send",
            body={"message": {"role": "ROLE_USER", "messageId": "o2", "contextId": "team-c1", "parts": [{"text": "What color?"}]}},
            headers=oh,
        )
        assert st == 200 and "Remember blue" in calls[1].prompt

        # Revoking token denies access immediately
        studio.api_tokens.revoke(op_tok["id"], owner_actor)
        assert _http(origin, path + "/agent-card.json", headers=oh)[0] == 403

        # Turning off a2a_exposed denies even a valid token
        studio.update_definition(
            "agents",
            agent["id"],
            {
                "name": "House Agent",
                "provider": "codex",
                "instructions": "Assist",
                "a2a_exposed": False,
                "revision": agent["revision"],
            },
        )
        assert _http(origin, path + "/agent-card.json", headers=vh)[0] == 403
        st, listed, _ = _http(origin, "/api/a2a/agents", headers=vh)
        assert st == 200 and listed["items"] == []
    finally:
        server.shutdown()
        server.server_close()
        studio.close()


def test_builtin_agents_opt_in_a2a_and_mcp_exposure(tmp_path, monkeypatch):
    mcp_token = "test-builtin-mcp-token-with-32-chars"
    monkeypatch.setenv("NEXUS_STUDIO_MCP_TOKEN", mcp_token)
    calls = []
    studio = StudioService(
        tmp_path,
        provider_factory=lambda _n: _make_provider(calls, prefix="builtin-reply")(),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        # Both built-in agents start unexposed
        st, agents_resp, _ = _http(origin, "/api/agents")
        assert st == 200
        builtins = {item["id"]: item for item in agents_resp["builtin_agents"]}
        assert set(builtins) == {"general-assistant", "studio-assistant"}
        assert builtins["general-assistant"]["a2a_exposed"] is False
        assert builtins["studio-assistant"]["a2a_exposed"] is False
        assert _http(origin, "/api/a2a/agents")[1]["items"] == []
        assert _http(origin, "/api/a2a/agents/studio-assistant/agent-card.json")[0] == 403
        assert _http(origin, "/api/a2a/agents/general-assistant/agent-card.json")[0] == 403

        # Opt both in via POST /api/agents/builtin/<id>/a2a
        headers = {"X-Nexus-Studio-Token": "csrf", "Content-Type": "application/json"}
        for aid in ("studio-assistant", "general-assistant"):
            st, toggled, _ = _http(
                origin,
                f"/api/agents/builtin/{aid}/a2a",
                body={"a2a_exposed": True},
                headers=headers,
            )
            assert st == 200 and toggled["a2a_exposed"] is True

        # Appears in directory and serves A2A 1.0 & 0.3 cards
        st, listed, _ = _http(origin, "/api/a2a/agents")
        assert st == 200
        ids = {item["id"] for item in listed["items"]}
        assert {"general-assistant", "studio-assistant"} <= ids
        for aid in ("studio-assistant", "general-assistant"):
            st, card10, _ = _http(
                origin,
                f"/api/a2a/agents/{aid}/agent-card.json",
                headers={"A2A-Version": "1.0"},
            )
            assert st == 200 and card10["supportedInterfaces"]
            st, card03, _ = _http(
                origin,
                f"/api/a2a/agents/{aid}/agent-card.json",
                headers={"A2A-Version": "0.3"},
            )
            assert st == 200 and card03["protocolVersion"] == "0.3.0"

        # Multi-turn chat on studio-assistant sets studio_assistant=True
        st, r1, _ = _http(
            origin,
            "/api/a2a/agents/studio-assistant/rest/message:send",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "sa-1",
                    "contextId": "sa-ctx",
                    "parts": [{"text": "Where are workflows saved?"}],
                }
            },
        )
        assert st == 200 and r1["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        run1 = studio.run(r1["task"]["id"])
        assert run1.get("studio_assistant") is True

        # Second turn reuses contextId
        st, r2, _ = _http(
            origin,
            "/api/a2a/agents/studio-assistant/rest/message:send",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "sa-2",
                    "contextId": "sa-ctx",
                    "parts": [{"text": "Summarize that"}],
                }
            },
        )
        assert st == 200 and "Where are workflows saved?" in calls[1].prompt

        # General assistant runs without agent_id or studio_assistant
        st, g1, _ = _http(
            origin,
            "/api/a2a/agents/general-assistant/rest/message:send",
            body={
                "message": {
                    "role": "ROLE_USER",
                    "messageId": "ga-1",
                    "contextId": "ga-ctx",
                    "parts": [{"text": "Say hi"}],
                }
            },
        )
        assert st == 200 and g1["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
        grun = studio.run(g1["task"]["id"])
        assert not grun.get("studio_assistant") and not grun.get("agent_id")

        # Unified MCP exposes both built-in targets automatically
        st, mcp_resp, _ = _http(
            origin,
            "/api/mcp",
            body={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "a2a_list_targets", "arguments": {"target_kind": "agent"}},
            },
            headers={
                "Authorization": f"Bearer {mcp_token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert st == 200 and not mcp_resp["result"]["isError"]
        assert {"general-assistant", "studio-assistant"} <= {
            item["id"] for item in mcp_resp["result"]["structuredContent"]["items"]
        }

        # Turning off revokes immediately
        st, off, _ = _http(
            origin,
            "/api/agents/builtin/studio-assistant/a2a",
            body={"a2a_exposed": False},
            headers=headers,
        )
        assert st == 200 and off["a2a_exposed"] is False
        assert _http(origin, "/api/a2a/agents/studio-assistant/agent-card.json")[0] == 403
    finally:
        server.shutdown()
        server.server_close()
        studio.close()


def test_builtin_agents_a2a_toggle_requires_builder_role(tmp_path):
    manager = NexusIdentity()
    policy = NexusTeamPolicy(
        project_key="sample",
        public_url="https://studio.example.test",
        login_url="https://studio.example.test/login?next=/",
        bindings={"owner": "owner", "operator": "operator", "viewer": "viewer"},
        manager=manager,
        environment_resolver=lambda _id: ({"OPENAI_API_KEY": "key"}, None),
    )
    studio = StudioService(
        tmp_path / "project", team_policy=policy, state_dir=tmp_path / "private-state"
    )
    try:
        owner = {"nexus_id": "owner", "role": "owner"}
        op_tok = studio.api_tokens.create({"name": "op", "role": "operator"}, owner)
        vw_tok = studio.api_tokens.create({"name": "vw", "role": "viewer"}, owner)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "csrf-root"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            base_headers = {
                "Host": "studio.example.test",
                "Origin": "https://studio.example.test",
                "Content-Type": "application/json",
            }
            for tok in (op_tok, vw_tok):
                h = {**base_headers, "Authorization": f"Bearer {tok['token']}"}
                st, _, _ = _http(
                    origin,
                    "/api/agents/builtin/studio-assistant/a2a",
                    body={"a2a_exposed": True},
                    headers=h,
                )
                assert st == 403
            oh = {**base_headers, "Authorization": f"Bearer {studio.api_tokens.create({'name': 'ow', 'role': 'owner'}, owner)['token']}"}
            st, res, _ = _http(
                origin,
                "/api/agents/builtin/studio-assistant/a2a",
                body={"a2a_exposed": True},
                headers=oh,
            )
            assert st == 200 and res["a2a_exposed"] is True
        finally:
            server.shutdown()
            server.server_close()
    finally:
        studio.close()
