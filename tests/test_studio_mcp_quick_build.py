"""Other tools request Quick Build drafts over MCP. No paid provider is called."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.test_quick_build import Model
from tests.test_studio_api_tokens import bearer
from tests.test_studio_team import team, wait  # noqa: F401

ARGS = {"request_id": "brief-37", "task": "Research and review", "effort": "low"}


@pytest.fixture
def model(team):  # noqa: F811
    model = Model()
    team[1].provider = lambda name, payload, builder=False: model
    return model


@pytest.fixture
def issue(team):  # noqa: F811
    def create(role="operator"):
        code, record = team[3](
            "/api/workbench/apitokens/create", {"name": "drafts", "role": role}, user="owner"
        )
        assert code == 201, record
        return record

    return create


@pytest.fixture
def tool(team):  # noqa: F811
    def call(token, arguments, name="create_quick_build"):
        status, body = team[3](
            "/api/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            extra=bearer(token["token"]),
        )
        assert status == 200, body
        return body.get("result") or {"isError": True, "error": body["error"]}

    return call


def test_a_token_creates_one_draft_and_can_poll_it(team, model, issue, tool):  # noqa: F811
    service, token = team[0], issue()
    result = tool(token, ARGS)
    assert not result["isError"], result
    receipt = result["structuredContent"]
    assert receipt.pop("trace_id")
    assert set(receipt) == {"request_id", "run_id", "build_id", "status", "studio_path"}
    run = wait(service, {"id": receipt["run_id"]})
    assert run["status"] == "completed", run
    assert run["api_token_id"] == token["id"] and run["requester_nexus_id"] == "owner"
    polled = tool(token, {"run_id": receipt["run_id"]}, name="get_run")["structuredContent"]
    assert polled["status"] == "completed"
    assert model.calls[0].metadata["worker_tools"] == "none"
    assert model.calls[0].effort == "low"

    draft = service.builder.get(receipt["build_id"])
    assert draft["status"] == "draft" and draft["owner_id"] == "owner"
    assert not service.definitions("workflows")

    again = tool(token, ARGS)["structuredContent"]
    assert {**again, "trace_id": ""} == {**receipt, "status": "completed", "trace_id": ""}
    assert tool(token, {**ARGS, "task": "Something else"})["isError"]
    assert len(model.calls) == len(service.records("runs")) == 1


def test_simultaneous_repeats_start_one_generation(team, model, issue, tool):  # noqa: F811
    token = issue()
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda _: tool(token, ARGS), range(6)))
    assert len({item["structuredContent"]["run_id"] for item in results}) == 1
    wait(team[0], {"id": results[0]["structuredContent"]["run_id"]})
    assert len(model.calls) == 1


def test_request_ids_belong_to_one_token(team, model, issue, tool):  # noqa: F811
    runs = {tool(issue(), ARGS)["structuredContent"]["run_id"] for _ in range(2)}
    assert len(runs) == 2
    for run in runs:
        wait(team[0], {"id": run})


def test_viewers_cannot_start_a_paid_draft(team, model, issue, tool):  # noqa: F811
    result = tool(issue("viewer"), ARGS)
    assert result["isError"] and "requires the operator role" in result["content"][0]["text"]
    assert not team[0].records("runs") and not model.calls


@pytest.mark.parametrize(
    "change",
    [
        {"worker_tools": "full"},
        {"build_id": "existing"},
        {"proposal": {}},
        {"provider": "unknown"},
        {"effort": "extreme"},
        {"request_id": ""},
        {"task": "  "},
    ],
)
def test_other_inputs_are_refused(team, model, issue, tool, change):  # noqa: F811
    assert tool(issue(), {**ARGS, **change})["isError"]
    assert not team[0].records("runs") and not model.calls
