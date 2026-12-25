"""Loopback HTTP, disposable Studio project and simulated team provider."""

import hashlib
import json
import secrets
from functools import partial

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_ghabs import PREFIX
from tests.test_studio_team import team, wait  # noqa: F401


@pytest.fixture(autouse=True)
def storage(request, tmp_path, monkeypatch):
    """Keep state in files, or in SQLite for tests that ask for both."""
    if getattr(request, "param", "files") == "sql":
        options = {"url": f"sqlite:///{tmp_path}/state.sqlite", "namespace": "ghabs", "workers": 1}
        monkeypatch.setattr(
            "tests.test_studio_team.StudioService", partial(StudioService, state_options=options)
        )


BOTH = pytest.mark.parametrize("storage", ["files", "sql"], indirect=True)


@pytest.fixture
def client(team, monkeypatch, tmp_path):  # noqa: F811
    service, policy, manager, request, calls = team
    policy.bindings["ghabs"] = "builder"
    for role in ("OWNER", "ATLAS"):
        (tmp_path / role).mkdir()
        monkeypatch.setenv(PREFIX + role + "_DIR", str(tmp_path / role))

    def simulated_review(key):
        return all((tmp_path / role / key).is_file() for role in ("OWNER", "ATLAS"))

    monkeypatch.setattr("nexus.core.studio_ghabs.approved", simulated_review)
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
    assert [i["id"] for i in call("studio_status")["agents"]] == ["reviewer"]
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
        ("edit", {**A, "id": "reviewer", "name": "X", "instructions": "x", "revision": "1"}),
        ("create", dict(**A, name="X", instructions="x", role="owner")),
        ("create", dict(**W, name="Y", steps=[{"id": "loop", "agent_type": "reviewer"}])),
    ]:
        assert rpc("tools/call", {"name": name, "arguments": args})[1]["result"]["isError"]
    params = {"name": "create", "arguments": dict(**A, name="X", instructions="x")}
    key = rpc("tools/call", params)[1]["result"]["structuredContent"]["pending_review"]
    (tmp_path / "OWNER" / key).touch()
    assert not rpc("tools/call", params)[1]["result"]["structuredContent"]["executed"]
    assert [i["id"] for i in call("studio_status")["agents"]] == ["reviewer"]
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
                    agents = json.loads(status.content[0].text)["agents"]
                    assert [agent["id"] for agent in agents] == ["reviewer"]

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


@BOTH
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


@BOTH
def test_private_jobs_are_isolated_between_projects(client, team, monkeypatch):  # noqa: F811
    rpc, call = client
    service, policy, manager, _, _ = team
    call("create", **A, name="Writer", instructions="Run")
    job = call("launch", **A, task="private", idempotency_key=secrets.token_hex(12))
    wait(service, job)
    assert call("studio_status")["runs"]
    # Deliberately reuse the same storage and Nexus ID under a different project.
    monkeypatch.setattr(policy, "project_key", "different")
    monkeypatch.setattr(manager, "has_project_access", lambda identity, project: True)
    monkeypatch.setenv(PREFIX + "PROJECT", "different")
    assert not call("studio_status")["runs"]
    for tool in ("get_run", "cancel", "pause", "checkpoint"):
        assert rpc("tools/call", {"name": tool, "arguments": {"run_id": job["id"]}})[1]["result"][
            "isError"
        ]


def test_read_only_start_offers_five_tools(client, team, monkeypatch):  # noqa: F811
    rpc, _ = client
    monkeypatch.setenv(PREFIX + "SCOPES", "read")
    team[1].bindings["ghabs"] = "viewer"
    for role in ("OWNER", "ATLAS"):
        monkeypatch.delenv(PREFIX + role + "_DIR")
    offered = {"studio_status", "inspect", "versions", "validate", "get_run"}
    assert {tool["name"] for tool in rpc("tools/list")[1]["result"]["tools"]} == offered
    # The viewer role alone also keeps it read-only.
    monkeypatch.setenv(PREFIX + "SCOPES", "read write execute destroy")
    assert {tool["name"] for tool in rpc("tools/list")[1]["result"]["tools"]} == offered
    team[2].revoked.add("ghabs")
    assert rpc("tools/list")[0] == 401


@pytest.mark.parametrize(
    "identity", ["ghabs-token-counter", "ghabs-secret-santa", "ghabs-desk-review-assistant"]
)
def test_ids_with_credential_words_stay_readable(client, identity):
    rpc, call = client
    agent = {"kind": "agents", "id": identity}
    story = {"kind": "workflows", "id": identity}
    created = call("create", **agent, name="Desk-Review-Assistant", instructions="Run")
    steps = [{"id": "desk-review-2026", "agent_type": identity}]
    call("create", **story, name="Story", steps=steps)
    status = call("studio_status")
    assert [i["id"] for i in status["agents"]] == [identity, "reviewer"]
    assert [i["id"] for i in status["workflows"]] == [identity]
    shown = call("inspect", **agent)
    assert shown["id"] == identity and shown["document"]["spec"]["agent_type"] == identity
    assert shown["document"]["metadata"]["name"] == "Desk-Review-Assistant"
    step = call("inspect", **story)["document"]["steps"][0]
    assert (step["id"], step["agent_type"]) == ("desk-review-2026", identity)
    version = call("versions", **agent)["items"][0]
    assert version["document"]["spec"]["agent_type"] == identity
    assert call("validate", **agent)["valid"] and call("validate", **story)["valid"]
    args = {**story, "task": "x", "idempotency_key": secrets.token_hex(12)}
    pending = rpc("tools/call", {"name": "launch", "arguments": args})[1]["result"]
    revisions = pending["structuredContent"]["revisions"]
    assert revisions["agents/" + identity] == created["revision"]


def test_api_keys_are_hidden_next_to_ids():
    from nexus.core.studio_ghabs import clean

    for text in (
        "sk-abcdefghijklmnop",
        "sk-proj-AbCd1234EfGh5678",
        "%20sk-Ab12Cd34Ef56Gh78",
        "\\nsk-ant-api03-AbCd1234EfGh5678",
        "ghabs_" + "ab12" * 16,
        "nxs_0123456789ab_" + "x" * 43,
    ):
        shown = clean({"ghabs-token-counter": f"ghabs-desk-review-2026-assistant {text}"})
        assert text[-6:] not in json.dumps(shown)
        assert "ghabs-desk-review-2026-assistant" in shown["ghabs-token-counter"]
    assert clean({"api_token": "x", "password": 1}) == dict.fromkeys(
        ("api_token", "password"), "[redacted]"
    )
    settings = [
        {"name": "X-Api-Key", "value": "ab12"},
        {"env": {"DB": "ab12"}},
        {"sk-Ab12Cd34Ef56Gh78": 1},
    ]
    assert "ab12" not in json.dumps(clean(settings)).lower()


@BOTH
def test_failed_change_is_audited(client, team, monkeypatch):  # noqa: F811
    rpc, call = client
    service = team[0]

    def broken(*args, **kwargs):
        raise OSError("password=fictional-value")

    monkeypatch.setattr(service.workspace_git, "commit", broken)
    with pytest.raises(AssertionError):
        call("create", **A, name="Writer", instructions="Run")
    assert (service.root / "agents" / (A["id"] + ".yaml")).is_file()
    (audit,) = service.records("ghabs-audit")
    assert (audit["status"], audit["action"]) == ("failed", "create")
    assert (audit["resource_id"], audit["project"]) == (A["id"], "sample")
    assert "fictional-value" not in json.dumps(audit)
    monkeypatch.undo()


def test_referenced_agent_and_missing_dependency(client, team):  # noqa: F811
    rpc, call = client
    service = team[0]
    agent = call("create", **A, name="Writer", instructions="Run")
    story = call("create", **W, name="Story", steps=[{"id": "a", "agent_type": A["id"]}])
    assert rpc("tools/call", {"name": "delete", "arguments": {**A, "revision": agent["revision"]}})[
        1
    ]["result"]["isError"]
    assert call("inspect", **A)["revision"] == agent["revision"]
    service.delete_definition("agents", A["id"])
    assert call("inspect", **W)["revision"] == story["revision"]
    assert call("versions", **W)["items"]
    launch = {**W, "task": "Broken", "idempotency_key": secrets.token_hex(12)}
    assert rpc("tools/call", {"name": "launch", "arguments": launch})[1]["result"]["isError"]
    replacement = call("create", kind="agents", id="ghabs-fix", name="Repair", instructions="Run")
    edited = call(
        "edit",
        **W,
        revision=story["revision"],
        name="Fixed",
        steps=[{"id": "b", "agent_type": replacement["id"]}],
    )
    assert call("validate", **W)["valid"]
    service.delete_definition("agents", replacement["id"])
    assert call("delete", **W, revision=edited["revision"])["deleted"]


@BOTH
def test_header_redaction_and_audit_ids(client, team):  # noqa: F811
    from nexus.core.studio_execution import _label

    rpc, call = client
    service = team[0]
    secret = "fictionalZ8327"
    text = f"Authorization: Bearer {secret}\nBearer {secret}\nAuthorization: Basic {secret}\npassword={secret}"
    assert secret not in _label(text)
    assert secret not in _label(f'{{"AUTHORIZATION": "Bearer {secret}"}}')
    item = call("create", **A, name="Writer", instructions=text)
    run = call("launch", **A, task=text, idempotency_key=secrets.token_hex(12))
    wait(service, run)
    service._update_run(run["id"], output=text, error=text)
    for name, args in [
        ("inspect", A),
        ("versions", A),
        ("studio_status", {}),
        ("get_run", {"run_id": run["id"]}),
        ("create", {**A, "name": "X", "bad": text}),
    ]:
        body = rpc("tools/call", {"name": name, "arguments": args})[1]
        assert secret not in json.dumps(body)
    audit = service.records("ghabs-audit")
    assert secret not in json.dumps([audit, item])
    assert any(
        event.get("run_id") == run["id"] and event["resource_id"] == A["id"] for event in audit
    )


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Basic abc {}",
        "HTTP_AUTHORIZATION=Digest username=a, response={}",
        "Proxy-Authorization: Negotiate {}",
        '{{"Authorization": "Basic {}"}}',
        '{{\\"Authorization\\": \\"Basic {}\\"}}',
        "('Authorization', 'Basic {}')",
        "Authorization:\n  Basic {}",
        "Authorization: Digest a=1,\r\n  response={}",
        "Bearer {}",
        "Bearer: '{}'",
        "STUDIO_BEARER={}",
        "bearer%20{}",
        '{{"api_key": "{}"}}',
        "client_secret='{}'",
        "https://user:{}@example.test/",
        "x" * 220 + "https://user:{}@example.test/",
    ],
)
def test_credential_forms_are_redacted(text):
    from nexus.core.studio_execution import _label
    from nexus.core.studio_ghabs import clean

    secret = "fictionalZ8327"
    text = text.format(secret)
    # The first characters are checked too, because a shortened secret is still a leak.
    for limit in (240, 32000):
        assert secret[:4] not in _label(text, limit)
    assert secret[:4] not in json.dumps(clean({"error": [text]}))
    assert _label("Authorization: Basic abc\nnext line").endswith("next line")


@BOTH
def test_resume_review_is_used_once(client, team, monkeypatch):  # noqa: F811
    from nexus.core.models import AgentResult

    rpc, call = client
    service, policy, _, _, _ = team

    class Broken:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            return AgentResult(success=False, output="", error="same failure")

    monkeypatch.setattr(policy, "provider", lambda *a, **kw: Broken())
    call("create", **A, name="Writer", instructions="Run")
    call("create", **W, name="Story", steps=[{"id": "draft", "agent_type": A["id"]}])
    run = call("launch", **W, task="Fable", idempotency_key=secrets.token_hex(12))
    assert wait(service, run)["status"] == "failed"
    first = call("checkpoint", run_id=run["id"])
    call("resume", run_id=run["id"], **first)
    assert wait(service, run)["status"] == "failed"
    # The same failure gives the same checkpoint, but the old approval is spent.
    second = call("checkpoint", run_id=run["id"])
    assert second == first
    args = {"run_id": run["id"], **second}
    result = rpc("tools/call", {"name": "resume", "arguments": args})[1]["result"]
    assert result["structuredContent"]["executed"] is False
    assert result["structuredContent"]["context"]["steps"][0]["id"] == "draft"


def test_schedule_reference_and_broken_target(client, team):  # noqa: F811
    from nexus.core.studio_ghabs import scheduled_context

    rpc, call = client
    service = team[0]
    agent = call("create", **A, name="Writer", instructions="Run")
    story = call("create", **W, name="Story", steps=[{"id": "a", "agent_type": A["id"]}])
    item = call(
        "schedule",
        id="ghabs-daily",
        name="Daily",
        target_kind="workflow",
        target_id=W["id"],
        task="Fable",
        run_at="2099-12-01T10:00:00Z",
        interval_seconds=86400,
    )

    def refused(name, **args):
        return rpc("tools/call", {"name": name, "arguments": args})[1]["result"]["isError"]

    assert refused("delete", **W, revision=story["revision"])
    item = call("set_schedule", id=item["id"], revision=item["revision"], enabled=True)
    assert scheduled_context(service, item)
    service.delete_definition("agents", agent["id"])
    with pytest.raises(PermissionError):
        scheduled_context(service, item)
    # A schedule with a broken target can still be paused and retired, not enabled.
    item = call("set_schedule", id=item["id"], revision=item["revision"], enabled=False)
    assert refused("set_schedule", id=item["id"], revision=item["revision"], enabled=True)
    call("archive_schedule", id=item["id"], revision=item["revision"])
    assert call("delete", **W, revision=story["revision"])["deleted"]


@pytest.mark.parametrize(
    "field,value",
    [("task", "changed"), ("interval_seconds", 120), ("run_at", "2099-12-03T10:00:00Z")],
)
def test_schedule_content_tampering(client, team, field, value):  # noqa: F811
    from nexus.core.studio_ghabs import scheduled_context

    _, call = client
    service = team[0]
    call("create", **A, name="Writer", instructions="Run")
    item = call(
        "schedule",
        id="ghabs-daily",
        name="Daily",
        target_kind="agent",
        target_id=A["id"],
        task="Fable",
        run_at="2099-12-01T10:00:00Z",
        interval_seconds=86400,
    )
    item = call("set_schedule", id=item["id"], revision=item["revision"], enabled=True)
    assert scheduled_context(service, item)
    item["data"][field] = value
    with pytest.raises(PermissionError):
        scheduled_context(service, item)


@BOTH
def test_two_pause_cycles_require_new_reviews(client, team, monkeypatch):  # noqa: F811
    import asyncio
    import threading

    rpc, call = client
    service, policy, _, _, calls = team
    starts = [threading.Event() for _ in range(2)]
    releases = [threading.Event() for _ in range(2)]
    fake = policy.provider("codex", {})
    original = fake.execute_agent

    async def blocked(context):
        i = len(calls)
        if i < 2:
            starts[i].set()
            await asyncio.to_thread(releases[i].wait, 8)
        return await original(context)

    fake.execute_agent = blocked
    monkeypatch.setattr(policy, "provider", lambda *a, **kw: fake)
    call("create", **A, name="Writer", instructions="Run")
    call(
        "create",
        **W,
        name="Story",
        steps=[{"id": i, "agent_type": A["id"]} for i in ("one", "two", "three")],
    )
    run = call("launch", **W, task="Fable", idempotency_key=secrets.token_hex(12))
    args = {"run_id": run["id"]}

    def proposal(name):
        return rpc("tools/call", {"name": name, "arguments": args})[1]["result"][
            "structuredContent"
        ]

    for i in range(2):
        try:
            assert starts[i].wait(5)
            pending = proposal("pause")
            assert pending["revisions"]["pause"]["generation"] == i
            assert not pending["executed"]
            call("pause", **args)
        finally:
            releases[i].set()
        assert wait(service, run)["operator_paused"]
        pending = proposal("continue_run")
        assert pending["revisions"]["pause"]["generation"] == i + 1
        assert pending["context"]["task"] == "Fable"
        assert [step["id"] for step in pending["context"]["steps"]] == ["one", "two", "three"]
        assert not pending["executed"]
        path = service._path("yaml-runs", run["id"])
        state = service._read(path)
        service._write(path, {**state, "outputs": {"step-1": "sensitive-fake-output"}})
        changed = proposal("continue_run")
        assert changed["pending_review"] != pending["pending_review"]
        assert "sensitive-fake-output" not in json.dumps(changed)
        service._write(path, state)
        call("continue_run", **args)
    assert wait(service, run)["status"] == "completed"


@BOTH
def test_read_scope_covers_the_project_and_nothing_else(client, team, monkeypatch):  # noqa: F811
    rpc, call = client
    service, policy, manager, _, _ = team
    monkeypatch.setenv(PREFIX + "SCOPES", "read")
    policy.bindings["ghabs"] = "viewer"
    # Definitions have no owner in Studio. Saved by alice, read by every project member.
    agent = service.save_definition(
        "agents",
        {
            "name": "Desk Editor",
            "instructions": "Edit text. password=fictional-value",
            "requester_nexus_id": "alice",
        },
    )
    graph = {
        "nodes": [
            {
                "id": "a",
                "name": "Edit",
                "agent_id": "desk-editor",
                "prompt": "Bearer fictional-value",
            }
        ],
        "edges": [{"source": "START", "target": "a"}],
    }
    service.save_definition("workflows", {"name": "Graph", "graph": graph})
    legacy = service.root / "agents" / "legacy.yaml"
    legacy.write_text(
        "metadata: {name: Legacy}\nspec: {agent_type: legacy, purpose: Old}\n"
        "env: {DB: fictional-value}\nheaders: [{name: X-Api-Key, value: fictional-value}]\n"
    )
    (service.root / "agents" / "broken.yaml").write_text("password: fictional-value: x")
    run = service.start_run(
        {"kind": "chat", "agent_id": "desk-editor", "task": "x", "requester_nexus_id": "alice"}
    )
    wait(service, run)
    service.catalog.save(
        "schedules",
        {
            "name": "Alice daily",
            "requester_nexus_id": "alice",
            "data": {
                "target_kind": "agent",
                "target_id": "desk-editor",
                "task": "private",
                "run_at": "2099-12-01T10:00:00Z",
                "interval_seconds": 0,
                "enabled": False,
            },
        },
    )

    outside = service.root / "settings.yaml"
    outside.write_text("database: fictional-value\n")
    (service.root / "agents" / "linked.yaml").symlink_to(outside)

    def refused(name, /, **args):
        body = rpc("tools/call", {"name": name, "arguments": args})[1]
        assert "fictional-value" not in json.dumps(body)
        return "error" in body or body["result"]["isError"]

    status = call("studio_status")
    assert set(status) == {"agents", "workflows", "runs", "schedules"}
    assert status["runs"] == status["schedules"] == []
    revisions = {i["id"]: i["revision"] for i in status["agents"]}
    assert set(revisions) == {"broken", "desk-editor", "legacy", "linked", "reviewer"}
    assert revisions["desk-editor"] == agent["revision"]
    assert revisions["broken"] is None and revisions["linked"] is None
    assert [i["id"] for i in status["workflows"]] == ["graph"]
    for kind, identity in (("agents", "desk-editor"), ("agents", "legacy"), ("workflows", "graph")):
        target = {"kind": kind, "id": identity}
        assert set(call("inspect", **target)) == {"id", "revision", "document"}
        assert len(call("versions", **target)["items"]) == 1
        for tool in ("inspect", "versions", "validate"):
            assert "fictional-value" not in json.dumps(call(tool, **target))
    assert call("validate", kind="agents", id="desk-editor")["valid"]
    assert call("validate", kind="workflows", id="graph")["valid"]
    for identity in ("broken", "linked", "missing", "../settings", "settings"):
        assert refused("inspect", kind="agents", id=identity)
        assert refused("versions", kind="agents", id=identity)
    assert refused("get_run", run_id=run["id"])
    # Changes keep to the ghabs- names, whatever the scopes.
    monkeypatch.setenv(PREFIX + "SCOPES", "read write execute destroy")
    policy.bindings["ghabs"] = "builder"
    other = {"kind": "agents", "id": "desk-editor"}
    assert refused("edit", **other, name="X", instructions="x", revision=agent["revision"])
    assert refused("delete", **other, revision=agent["revision"])
    assert refused("activate", **other, version=agent["revision"], revision=agent["revision"])
    assert refused("launch", **other, task="x", idempotency_key=secrets.token_hex(12))
    assert refused("cancel", run_id=run["id"])
    # Another project or revoked access closes everything.
    monkeypatch.setenv(PREFIX + "PROJECT", "other")
    assert rpc("tools/call", {"name": "studio_status", "arguments": {}})[0] == 401
    monkeypatch.setenv(PREFIX + "PROJECT", "sample")
    manager.revoked.add("ghabs")
    assert rpc("tools/call", {"name": "inspect", "arguments": other})[0] == 401
