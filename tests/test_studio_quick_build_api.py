"""Local HTTP and real MCP SDK tests with no paid provider or external Studio."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from threading import Thread

import pytest

from nexus.core.studio_quick_build_api import API_PATH, MCP_PATH
from nexus.studio import make_studio_handler
from nexus.tools.mcp_remote import remote_mcp
from tests.test_quick_build import Model
from tests.test_studio_api_tokens import bearer
from tests.test_studio_team import team, wait  # noqa: F401

ARGS = {
    "request_id": "qb.test-1",
    "task": "Research and review",
    "provider": "codex",
    "effort": "low",
}


def issue(request, role="operator"):
    code, record = request(
        "/api/workbench/apitokens/create", {"name": "drafts", "role": role}, user="owner"
    )
    assert code == 201
    return record


def rpc(name, args):
    return {
        "jsonrpc": "2.0",
        "id": 42,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }


@pytest.fixture
def app(team):  # noqa: F811
    studio, policy, _, request, _ = team
    model = Model()
    policy.provider = lambda name, payload, builder=False: model
    return studio, request, model, issue(request)


def test_real_sdk_and_rest_recover_one_draft(app):
    studio, request, model, token = app
    headers = bearer(token["token"])
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(studio, "unused"))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}" + MCP_PATH
    sdk_headers = {**headers, "Host": "studio.example.test"}

    def invoke(tool=None, args=None):
        data = asyncio.run(remote_mcp(url, headers=sdk_headers, tool=tool, arguments=args))
        return json.loads(data) if tool else data

    try:
        assert {t["name"] for t in invoke()} == {"create_quick_build", "get_quick_build"}
        result = invoke("create_quick_build", ARGS)
        run = wait(studio, {"id": result["run_id"]})
        assert run["status"] == "completed", run
        assert run["api_token_id"] == token["id"] and run["requester_nexus_id"] == "owner"
        draft = studio.builder.get(result["build_id"])
        assert draft["status"] == "draft" and draft["owner_id"] == "owner"
        assert not studio.definitions("workflows")
        assert model.calls[0].metadata["worker_tools"] == "none"
        assert model.calls[0].effort == "low"
        status = invoke("get_quick_build", {"request_id": ARGS["request_id"]})
        assert status == {**result, "status": "completed"}
        assert set(status) == {"request_id", "run_id", "build_id", "status", "studio_path"}
        assert request(API_PATH, ARGS, extra=headers) == (202, status)
        assert invoke("create_quick_build", ARGS) == status
        assert request(API_PATH, {**ARGS, "task": "Different"}, extra=headers)[0] == 409
        assert len(model.calls) == len(studio.records("runs")) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_concurrent_rest_and_mcp_submit_once(app):
    studio, request, model, token = app
    headers = bearer(token["token"])

    def submit(i):
        if i % 2:
            code, payload = request(MCP_PATH, rpc("create_quick_build", ARGS), extra=headers)
            assert code == 200
            return payload["result"]["structuredContent"]["run_id"]
        code, payload = request(API_PATH, ARGS, extra=headers)
        assert code == 202
        return payload["run_id"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = set(pool.map(submit, range(4)))
    assert len(ids) == 1
    assert wait(studio, {"id": ids.pop()})["status"] == "completed"
    assert len(model.calls) == 1


def test_token_and_origin_checks(app):
    studio, request, model, token = app
    viewer = issue(request, "viewer")
    revoked = issue(request)
    assert request(f"/api/workbench/apitokens/{revoked['id']}/revoke", {}, user="owner")[0] == 200
    for path, body in [(MCP_PATH, rpc("create_quick_build", ARGS)), (API_PATH, ARGS)]:
        assert request(path, body)[0] == 401
        assert request(path, body, user="owner")[0] == 401
        assert request(path, body, extra=bearer("not-an-api-token"))[0] == 401
        assert request(path, body, extra=bearer(revoked["token"]))[0] == 401
        assert request(path, body, extra=bearer(viewer["token"]))[0] == 403
        foreign = {**bearer(token["token"]), "Origin": "https://other.example.test"}
        assert request(path, body, extra=foreign)[0] in {401, 403}
    assert not model.calls and not studio.records("runs")


def test_strict_create_and_no_management_tools(app):
    studio, request, model, token = app
    headers = bearer(token["token"])
    for change in (
        {"request_id": ""},
        {"request_id": "../other"},
        {"task": " "},
        {"provider": "bad"},
        {"worker_tools": "shell"},
        {"requester_nexus_id": "alice"},
        {"_role": "owner"},
        {"build_id": "existing"},
        {"revision": 1},
        {"apply": True},
        {"proposal": {}},
        {"task": "a" * 16001},
        {"model": 123},
        {"effort": "impossible"},
    ):
        args = {**ARGS, **change}
        assert request(API_PATH, args, extra=headers)[0] == 400, change.keys()
        result = request(MCP_PATH, rpc("create_quick_build", args), extra=headers)[1]["result"]
        assert result["isError"] and token["token"] not in str(result)
    for name in ("apply_build", "activate", "submit_task"):
        assert "error" in request(MCP_PATH, rpc(name, ARGS), extra=headers)[1]
    assert not model.calls and not studio.records("runs")


def test_one_request_id_starts_one_draft_on_every_address(app):
    studio, request, model, token = app
    headers = bearer(token["token"])
    unified = request("/api/mcp", rpc("create_quick_build", ARGS), extra=headers)[1]["result"]
    run_id = unified["structuredContent"]["run_id"]
    wait(studio, {"id": run_id})
    own = request(MCP_PATH, rpc("create_quick_build", ARGS), extra=headers)[1]["result"]
    assert own["structuredContent"]["run_id"] == run_id
    code, receipt = request(API_PATH, ARGS, extra=headers)
    assert (code, receipt["run_id"]) == (202, run_id)
    lookup = rpc("get_quick_build", {"request_id": ARGS["request_id"]})
    found = request(MCP_PATH, lookup, extra=headers)[1]["result"]["structuredContent"]
    assert found == receipt
    assert len(model.calls) == len(studio.records("runs")) == 1


def test_status_belongs_to_one_token(app):
    studio, request, model, token = app
    code, result = request(API_PATH, ARGS, extra=bearer(token["token"]))
    assert code == 202
    wait(studio, {"id": result["run_id"]})
    other = bearer(issue(request)["token"])
    lookup = rpc("get_quick_build", {"request_id": ARGS["request_id"]})
    reply = request(MCP_PATH, lookup, extra=other)[1]["result"]
    assert reply["isError"] and result["build_id"] not in str(reply)


def test_an_interrupted_launch_is_never_repeated(app, monkeypatch):
    studio, request, model, token = app
    headers = bearer(token["token"])
    write = studio._write

    def interrupted(path, value):
        if path.parent.name == "runs":
            raise OSError("Interrupted before the run was saved")
        write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(studio, "_write", interrupted)
        assert request(API_PATH, ARGS, extra=headers)[0] >= 400
    code, reply = request(API_PATH, ARGS, extra=headers)
    assert code == 409 and "Review Activity" in reply["error"]
    lookup = rpc("get_quick_build", {"request_id": ARGS["request_id"]})
    assert request(MCP_PATH, lookup, extra=headers)[1]["result"]["isError"]
    assert not model.calls and not studio.records("runs")


def test_a_refused_start_can_be_repeated(app, monkeypatch):
    studio, request, model, token = app
    headers = bearer(token["token"])

    def refuse(*args):
        raise ValueError("Sign in again")

    with monkeypatch.context() as patch:
        patch.setattr(studio.run_checks, "before_start", refuse)
        assert request(API_PATH, ARGS, extra=headers)[0] == 400
    code, receipt = request(API_PATH, ARGS, extra=headers)
    assert code == 202
    assert wait(studio, {"id": receipt["run_id"]})["status"] == "completed"
    assert len(model.calls) == 1
