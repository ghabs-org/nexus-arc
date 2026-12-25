"""Loopback HTTP, disposable Studio project and simulated team provider."""

import hashlib
import json
import secrets

import pytest

from nexus.core.studio_ghabs import PREFIX
from tests.test_studio_team import team, wait  # noqa: F401


@pytest.fixture
def client(team, monkeypatch, tmp_path):  # noqa: F811
    service, policy, manager, request, calls = team
    policy.bindings["ghabs"] = "builder"
    for role in ("OWNER", "ATLAS"):
        (tmp_path / role).mkdir()
        monkeypatch.setenv(PREFIX + role + "_DIR", str(tmp_path / role))
    token = "ghabs_" + secrets.token_hex(32)
    monkeypatch.setenv(PREFIX + "TOKEN_SHA256", hashlib.sha256(token.encode()).hexdigest())
    monkeypatch.setenv(PREFIX + "PROJECT", "sample")
    monkeypatch.setenv(PREFIX + "SCOPES", "read write execute destroy")

    def rpc(method, params=None, bearer=token, **kwargs):
        return request(
            "/api/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            extra={"Authorization": "Bearer " + bearer, "X-Principal-Id": "owner"},
            **kwargs,
        )

    def call(name, /, **args):
        status, body = rpc("tools/call", {"name": name, "arguments": args})
        assert status == 200, body
        result = body["result"]
        assert not result["isError"], result
        data = result["structuredContent"]
        if "pending_review" in data:
            for role in ("OWNER", "ATLAS"):
                (tmp_path / role / data["pending_review"]).touch()
            return call(name, **args)
        return data

    return rpc, call


A = {"kind": "agents", "id": "ghabs-writer"}
W = {"kind": "workflows", "id": "ghabs-story"}


def test_lifecycle(client, team):  # noqa: F811
    rpc, call = client
    service, _, _, _, calls = team
    assert rpc("initialize")[1]["result"]["capabilities"] == {"tools": {}}
    assert call("studio_status")["agents"] == []
    a = call("create", **A, name="Writer", instructions="Write fiction")
    assert call("validate", **A)["valid"]
    assert call("inspect", **A)["revision"] == a["revision"]
    b = call("edit", **A, name="Writer", instructions="Edit fiction", revision=a["revision"])
    assert len(call("versions", **A)["items"]) == 2
    call("activate", **A, version=a["revision"], revision=b["revision"])
    w = call(
        "create",
        **W,
        name="Story",
        steps=[
            {"id": "draft", "agent_type": A["id"]},
            {"id": "edit", "agent_type": A["id"], "prompt": "Edit {result}"},
        ],
    )
    assert call("validate", **W)["valid"]
    for target in [A, W]:
        launch = dict(**target, task="A fable", idempotency_key=secrets.token_hex(12))
        run = call("launch", **launch)
        assert call("launch", **launch)["id"] == run["id"]
        result = wait(service, run)
        assert result["status"] == "completed", result.get("error")
        assert "Private evidence reply" in call("get_run", run_id=run["id"])["output"]
    assert len(calls) == 3
    assert all(c.agent_name == A["id"] for c in calls)
    assert "Write fiction" not in json.dumps(service.records("ghabs-audit", limit=None))
    call("delete", **W, revision=w["revision"])


def test_denials(client, team, monkeypatch, tmp_path):  # noqa: F811
    rpc, call = client
    service, policy, manager, _, _ = team
    assert rpc("initialize", bearer="bad")[0] == 401
    assert rpc("initialize", user="owner")[0] == 401
    assert "error" in rpc("resources/list")[1]
    assert "error" in rpc("tools/call", {"name": "start_run"})[1]
    for name, args in [
        ("inspect", {"kind": "agents", "id": "reviewer"}),
        ("create", dict(**A, name="X", instructions="x", role="owner")),
        ("create", dict(**W, name="Y", steps=[{"id": "loop", "agent_type": "reviewer"}])),
    ]:
        assert rpc("tools/call", {"name": name, "arguments": args})[1]["result"]["isError"]
    params = {"name": "create", "arguments": dict(**A, name="X", instructions="x")}
    key = rpc("tools/call", params)[1]["result"]["structuredContent"]["pending_review"]
    (tmp_path / "OWNER" / key).touch()
    assert not rpc("tools/call", params)[1]["result"]["structuredContent"]["executed"]
    assert not call("studio_status")["agents"]
    monkeypatch.setenv(PREFIX + "SCOPES", "read")
    assert "error" in rpc("tools/call", params)[1]
    monkeypatch.setenv(PREFIX + "SCOPES", "read write")
    policy.bindings["ghabs"] = "owner"
    assert rpc("initialize")[0] == 401
    policy.bindings["ghabs"] = "viewer"
    assert "error" in rpc("tools/call", params)[1]
    manager.revoked.add("ghabs")
    assert rpc("initialize")[0] == 401
    manager.revoked.clear()
    monkeypatch.setenv(PREFIX + "PROJECT", "other")
    assert rpc("tools/list")[0] == 401


def test_schedules_and_waiting_gate(client, team):  # noqa: F811
    rpc, call = client
    service, _, _, _, calls = team
    call("create", **A, name="Writer", instructions="Write fiction")
    call(
        "create",
        **W,
        name="Story",
        steps=[{"id": "draft", "agent_type": A["id"], "require_human_approval": True}],
    )
    run = call("launch", **W, task="Fable", idempotency_key=secrets.token_hex(12))
    assert wait(service, run)["status"] == "waiting"
    assert rpc(
        "tools/call", {"name": "resume", "arguments": {"run_id": run["id"], "digest": "fake"}}
    )[1]["result"]["isError"]
    call("cancel", run_id=run["id"])
    assert wait(service, run)["status"] == "cancelled"
    assert not calls
    item = call(
        "schedule",
        id="ghabs-weekly",
        name="Weekly",
        target_kind="workflow",
        target_id=W["id"],
        task="Fable",
        run_at="2099-12-01T10:00:00Z",
        interval_seconds=604800,
    )
    assert not item["data"]["enabled"]
    for enabled in (True, False):
        item = call("set_schedule", id=item["id"], revision=item["revision"], enabled=enabled)
        assert item["data"]["enabled"] == enabled
    call("archive_schedule", id=item["id"], revision=item["revision"])
    assert not call("studio_status")["schedules"]


def test_private_failure_retry(client, team, monkeypatch):  # noqa: F811
    from nexus.core.models import AgentResult

    rpc, call = client
    service, policy, _, request, calls = team
    private = request("/api/runs", {"task": "private", "agent_id": "reviewer"}, user="alice")[1]
    wait(service, private)
    assert not call("studio_status")["runs"]
    assert rpc("tools/call", {"name": "get_run", "arguments": {"run_id": private["id"]}})[1][
        "result"
    ]["isError"]
    call("create", **A, name="Writer", instructions="Write fiction")
    call("create", **W, name="Story", steps=[{"id": "draft", "agent_type": A["id"]}])
    provider = policy.provider

    class Broken:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            return AgentResult(success=False, output="", error="token=fictional-value")

    monkeypatch.setattr(policy, "provider", lambda *a, **kw: Broken())
    run = call("launch", **W, task="Fable", idempotency_key=secrets.token_hex(12))
    assert wait(service, run)["status"] == "failed"
    status = call("get_run", run_id=run["id"])
    assert status["error"] and "fictional-value" not in json.dumps(status)
    checkpoint = call("checkpoint", run_id=run["id"])
    monkeypatch.setattr(policy, "provider", provider)
    call("resume", run_id=run["id"], **checkpoint)
    assert wait(service, run)["status"] == "completed"


def test_sdk_transport(client, team, monkeypatch):  # noqa: F811
    import asyncio
    import threading
    from http.server import ThreadingHTTPServer

    from nexus.studio import make_studio_handler

    mcp = pytest.importorskip("mcp")
    transport = pytest.importorskip("mcp.client.streamable_http")
    if not hasattr(transport, "streamable_http_client"):
        pytest.skip("Requires the streamable HTTP client")
    http = getattr(transport, "httpx2", None)
    if http is None:
        import httpx as http
    token = "ghabs_" + secrets.token_hex(32)
    monkeypatch.setenv(PREFIX + "TOKEN_SHA256", hashlib.sha256(token.encode()).hexdigest())

    async def connect(url):
        async with http.AsyncClient(
            headers={"Host": "studio.example.test", "Authorization": "Bearer " + token},
            trust_env=False,
        ) as session:
            async with transport.streamable_http_client(url, http_client=session) as streams:
                async with mcp.ClientSession(streams[0], streams[1]) as sdk:
                    await sdk.initialize()
                    tools = await sdk.list_tools()
                    assert "launch" in {t.name for t in tools.tools}
                    status = await sdk.call_tool("studio_status", {})
                    assert json.loads(status.content[0].text)["agents"] == []

    with ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(team[0], "test")) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(
                asyncio.wait_for(connect(f"http://127.0.0.1:{server.server_port}/api/mcp"), 10)
            )
        finally:
            server.shutdown()
            thread.join()


def test_pause_does_not_decide_next_gate(client, team, monkeypatch):  # noqa: F811
    import asyncio
    import threading

    rpc, call = client
    service, policy, _, _, calls = team
    started, release = threading.Event(), threading.Event()
    fake = policy.provider("codex", {})
    original = fake.execute_agent

    async def blocked(context):
        started.set()
        await asyncio.to_thread(release.wait, 5)
        return await original(context)

    fake.execute_agent = blocked
    monkeypatch.setattr(policy, "provider", lambda *a, **kw: fake)
    call("create", **A, name="Writer", instructions="Write fiction")
    call(
        "create",
        **W,
        name="Story",
        steps=[
            {"id": "draft", "agent_type": A["id"]},
            {"id": "edit", "agent_type": A["id"], "require_human_approval": True},
        ],
    )
    run = call("launch", **W, task="Fable", idempotency_key=secrets.token_hex(12))
    try:
        assert started.wait(4)
        assert call("pause", run_id=run["id"])["pause_requested"]
    finally:
        release.set()
    assert wait(service, run)["operator_paused"]
    call("continue_run", run_id=run["id"])
    assert wait(service, run)["awaiting_approval"]
    assert rpc("tools/call", {"name": "continue_run", "arguments": {"run_id": run["id"]}})[1][
        "result"
    ]["isError"]
    assert len(calls) == 1


def test_scheduled_dispatch_pins_agent_revision(client, team):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from nexus.core.studio_schedules import StudioSchedules

    _, call = client
    service, _, _, _, calls = team
    a = call("create", **A, name="Writer", instructions="Write fiction")
    when = datetime.now(UTC) + timedelta(days=10)
    item = call(
        "schedule",
        id="ghabs-weekly",
        name="Weekly",
        target_kind="agent",
        target_id=A["id"],
        task="Fable",
        run_at=when.isoformat(),
        interval_seconds=604800,
    )
    call("set_schedule", id=item["id"], revision=item["revision"], enabled=True)
    scheduler = StudioSchedules(service)
    scheduler.tick(when)
    scheduler.tick(when)
    jobs = call("studio_status")["runs"]
    assert len(jobs) == 1
    assert wait(service, jobs[0])["status"] == "completed"
    call("edit", **A, name="Writer", instructions="Edit fiction", revision=a["revision"])
    scheduler.tick(when + timedelta(days=8))
    assert len(calls) == 1
    occurrences = sorted(service.records("schedule-occurrences"), key=lambda row: row["due_at"])
    assert [row["status"] for row in occurrences] == ["queued", "dispatch-failed"]


def test_bot_demo(client, team):  # noqa: F811
    import runpy
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    demo = runpy.run_path(str(root / "examples/nexus-bot/scripts/ghabs_mcp_demo.py"))
    run = demo["story"](client[1])
    assert wait(team[0], run)["status"] == "completed"
    assert [c.agent_name for c in team[4]] == ["ghabs-author", "ghabs-author"]


def test_concurrent_launch_and_redaction(client, team):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    _, call = client
    call("create", **A, name="Writer", instructions="password=fictional-value")
    assert "fictional-value" not in json.dumps(call("inspect", **A))
    args = {**A, "task": "Fable", "idempotency_key": secrets.token_hex(12)}
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = list(pool.map(lambda _: call("launch", **args), range(3)))
    assert len({job["id"] for job in jobs}) == 1
    assert wait(team[0], jobs[0])["status"] == "completed"
    assert len(team[4]) == 1
