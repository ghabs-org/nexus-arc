"""Unified MCP follows the same roles, ownership and CSRF rules as the REST API."""

import base64

import pytest

from nexus.connectors.run_as import run_as_authority
from nexus.connectors.run_as_grants import GRANTS_DB_ENV, reset_default_grant_store
from nexus.core.studio_mcp_server import UNIFIED_TOOL_ROLES, StudioMCPServer
from tests.test_studio_team import team, wait  # noqa: F401

TOKEN = "test-unified-mcp-token-with-32-characters"


@pytest.fixture(autouse=True)
def grants(tmp_path, monkeypatch):
    monkeypatch.setenv(GRANTS_DB_ENV, str(tmp_path / "grants.sqlite"))
    monkeypatch.setattr(run_as_authority, "_grants", None)
    reset_default_grant_store()
    yield
    reset_default_grant_store()


@pytest.fixture
def rpc(team):  # noqa: F811
    request = team[3]

    def call(method, params=None, **kwargs):
        return request(
            "/api/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            **kwargs,
        )

    return call


@pytest.fixture
def tool(rpc):
    def call(name, arguments=None, **kwargs):
        status, body = rpc("tools/call", {"name": name, "arguments": arguments or {}}, **kwargs)
        assert status == 200, body
        return body["result"]

    return call


def denied(result, text):
    return result["isError"] and text in result["content"][0]["text"]


def test_every_unified_tool_declares_a_role():
    assert set(UNIFIED_TOOL_ROLES) == {item["name"] for item in StudioMCPServer.unified_tools()}


def test_tools_without_a_policy_are_refused(team, monkeypatch):  # noqa: F811
    monkeypatch.delitem(UNIFIED_TOOL_ROLES, "studio_status")
    with pytest.raises(PermissionError, match="no access policy"):
        team[0].mcp_server._call_unified_tool(
            "studio_status", {}, principal_id="owner", actor=None
        )


@pytest.mark.parametrize("user", ["viewer", "bob"])
def test_authoring_needs_the_builder_role(team, tool, user):  # noqa: F811
    service = team[0]
    agent = {"name": "New agent", "instructions": "Help", "provider": "codex"}
    prompt = {"kind": "prompts", "name": "Greeting", "data": {"content": "Hi", "variables": {}}}
    assert denied(tool("save_agent", agent, user=user), "requires the builder role")
    assert denied(tool("save_catalog_item", prompt, user=user), "requires the builder role")
    assert denied(
        tool("agent_memory_put", {"agent_id": "a", "key": "k", "value": "v"}, user=user),
        "requires the builder role",
    )
    assert denied(tool("create_volume", {"name": "shared"}, user=user), "requires the builder role")
    assert [item["id"] for item in service.definitions("agents")] == ["reviewer"]
    assert not service.catalog.list("prompts") and not service.volumes.list_volumes()


def test_builder_can_author_but_not_change_owner_only_resources(team, tool):  # noqa: F811
    saved = tool(
        "save_agent",
        {"name": "New agent", "instructions": "Help", "provider": "codex"},
        user="alice",
    )
    assert saved["isError"] is False
    connector = {"kind": "connectors", "name": "Database", "data": {"type": "sqlite"}}
    assert denied(tool("save_catalog_item", connector, user="alice"), "requires the owner role")


def test_runs_stay_private_to_their_owner(team, tool):  # noqa: F811
    service, _, _, request, _ = team
    status, run = request("/api/runs", {"task": "Private", "agent_id": "reviewer"}, user="alice")
    assert status == 202, run
    wait(service, run)
    for user in ("viewer", "bob"):
        assert denied(tool("get_run", {"run_id": run["id"]}, user=user), "private to another user")
        assert denied(
            tool("get_cancel_status", {"run_id": run["id"]}, user=user), "private to another user"
        )
        assert tool("list_runs", user=user)["structuredContent"]["items"] == []
    for user in ("alice", "owner"):
        items = tool("list_runs", user=user)["structuredContent"]["items"]
        assert [item["id"] for item in items] == [run["id"]]
        assert tool("get_run", {"run_id": run["id"]}, user=user)["isError"] is False
    assert denied(tool("cancel_run", {"run_id": run["id"]}, user="viewer"), "operator role")


def test_artifacts_and_reports_stay_private(team, tool, rpc):  # noqa: F811
    service = team[0]
    artifact = service.catalog.save(
        "artifacts",
        {
            "name": "Notes",
            "data": {
                "filename": "notes.txt",
                "content_base64": base64.b64encode(b"for alice only").decode(),
            },
            "requester_nexus_id": "alice",
        },
    )
    service._write(
        service._path("evaluation-reports", "report1"), {"id": "report1", "owner_id": "alice"}
    )
    uri = "studio://artifacts/" + artifact["id"]
    item = {"kind": "artifacts", "id": artifact["id"]}
    listed = tool("list_catalog", {"kind": "artifacts"}, user="bob")["structuredContent"]
    assert listed["items"] == []
    assert denied(tool("get_catalog_item", item, user="bob"), "private to another user")
    assert denied(
        tool("get_evaluation_report", {"report_id": "report1"}, user="bob"),
        "private to another user",
    )
    assert tool("list_evaluation_reports", user="bob")["structuredContent"]["items"] == []
    assert rpc("resources/list", user="bob")[1]["result"]["resources"] == []
    assert rpc("resources/read", {"uri": uri}, user="bob")[1]["error"]["code"] == -32003
    assert tool("get_catalog_item", item, user="alice")["isError"] is False
    assert len(rpc("resources/list", user="alice")[1]["result"]["resources"]) == 1
    # Another builder cannot replace or archive it either.
    team[1].bindings["bob"] = "builder"
    assert denied(tool("archive_catalog_item", item, user="bob"), "private to another user")
    assert denied(
        tool("save_catalog_item", {**item, "name": "Mine", "data": {"content": "x"}}, user="bob"),
        "private to another user",
    )


def test_missing_resource_is_a_protocol_error(rpc):
    status, body = rpc("resources/read", {"uri": "studio://artifacts/missing"}, user="owner")
    assert status == 200 and body["error"]["code"] == -32002


def test_run_as_grants_only_lend_your_own_credentials(tool):
    scopes = ["linkedin.connection.use"]
    grant = {"grantor": "alice", "grantee": "bob", "scopes": scopes, "grant_id": "g1"}
    assert denied(tool("create_run_as_grant", grant, user="bob"), "another account")
    assert denied(tool("create_run_as_grant", grant, user="viewer"), "operator role")
    assert tool("create_run_as_grant", grant, user="alice")["isError"] is False
    # An existing grant cannot be replaced by reusing its ID.
    replacement = {**grant, "grantor": "bob", "grantee": "alice"}
    assert denied(tool("create_run_as_grant", replacement, user="bob"), "another account")
    assert len(tool("list_run_as_grants", user="bob")["structuredContent"]["grants"]) == 1
    assert tool("list_run_as_grants", user="viewer")["structuredContent"]["grants"] == []
    assert len(tool("list_run_as_grants", user="owner")["structuredContent"]["grants"]) == 1
    # The grantee may give the access up.
    assert tool("revoke_run_as_grant", {"grant_id": "g1"}, user="bob")["structuredContent"][
        "revoked"
    ]


def test_connector_actions_need_the_account_or_a_grant(tool):
    post = {"content": "Hello", "campaign_id": "c1", "dry_run": True}
    own = tool("linkedin_publish", post, user="bob")
    assert own["structuredContent"]["nexus_id"] == "bob"
    other = {**post, "nexus_id": "alice"}
    assert denied(tool("linkedin_publish", other, user="bob"), "no active delegation")
    assert denied(
        tool("linkedin_auth_status", {"nexus_id": "alice"}, user="bob"), "no active delegation"
    )
    # Naming another principal in a header does not change who is signed in.
    header = {"X-Principal-Id": "alice"}
    assert denied(tool("linkedin_publish", other, user="bob", extra=header), "no active delegation")
    tool(
        "create_run_as_grant",
        {"grantor": "alice", "grantee": "bob", "scopes": ["linkedin.connection.use"]},
        user="alice",
    )
    assert tool("linkedin_publish", other, user="bob")["structuredContent"]["nexus_id"] == "alice"


def test_cookie_sessions_need_the_workspace_token(team, rpc):  # noqa: F811
    service = team[0]
    assert rpc("ping", user="alice")[0] == 200
    assert rpc("ping", user="alice", csrf="wrong")[0] == 403
    assert rpc("ping")[0] == 401
    created = service.api_tokens.create({"name": "MCP", "role": "operator"}, service_actor("owner"))
    bearer = {"Authorization": "Bearer " + created["token"]}
    assert rpc("ping", extra=bearer)[0] == 200


def service_actor(identity):
    return {"nexus_id": identity, "role": identity, "session_id": "d" * 32}


def test_operator_token_keeps_deployment_wide_access(team, tool, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEXUS_STUDIO_MCP_TOKEN", TOKEN)
    bearer = {"Authorization": "Bearer " + TOKEN, "X-Principal-Id": "deploy-bot"}
    assert tool("create_volume", {"name": "shared"}, extra=bearer)["isError"] is False
    # Sending the token alongside a session does not raise the member's own role.
    assert denied(
        tool("create_volume", {"name": "other"}, user="viewer", extra=bearer), "builder role"
    )


@pytest.mark.parametrize(
    "name, arguments",
    [
        ("create_quick_build", {"request_id": "draft-1", "task": "Review a paper"}),
        ("start_run", {"target_kind": "agent", "target_id": "any", "task": "Hello"}),
    ],
)
def test_the_shared_secret_is_told_to_use_an_api_token(team, tool, monkeypatch, name, arguments):  # noqa: F811
    monkeypatch.setenv("NEXUS_STUDIO_MCP_TOKEN", TOKEN)
    result = tool(name, arguments, extra={"Authorization": "Bearer " + TOKEN})
    assert denied(result, "Workspace tools, Controls, API tokens")
    assert TOKEN not in str(result) and not team[0].records("runs")
