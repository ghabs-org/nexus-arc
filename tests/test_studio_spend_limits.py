import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_spend_limits import SpendLimitReachedError

TABLE = {"models": {"vendor/model-a": {"input_per_mtok": 2.0, "output_per_mtok": 10.0}}}


@pytest.fixture
def studio(tmp_path, monkeypatch):
    service = StudioService(tmp_path)
    monkeypatch.setattr(service.telemetry, "pricing_table", lambda actor=None: TABLE)
    yield service
    service.close()


def trace(
    studio,
    *,
    owner=None,
    model="vendor/model-a",
    provider="agent-link",
    tokens=(0, 0),
    when=None,
    usage=True,
):
    row = {
        "id": uuid.uuid4().hex,
        "run_id": "r",
        "owner_id": owner,
        "provider": provider,
        "model": model,
        "status": "completed",
        "created_at": when or datetime.now(UTC).isoformat(),
    }
    if usage:
        row["usage"] = {"prompt_tokens": tokens[0], "completion_tokens": tokens[1]}
    studio._write(studio._path("invocation-traces", row["id"]), row)
    studio.spend_limits._cache = None


def save(studio, actor=None, **values):
    current = studio.spend_limits.config()
    return studio.spend_limits.save({"revision": current["revision"], **values}, actor)


def test_spend_prices_this_month_and_counts_unknown_cost_apart(studio):
    trace(studio, tokens=(1_000_000, 100_000))  # $2 + $1
    trace(studio, provider="codex", model="gpt", tokens=(5_000_000, 0))  # subscription: $0
    trace(studio, model="vendor/unpriced", tokens=(1_000_000, 0))  # no tariff: unknown
    trace(studio, usage=False)  # no token report: unknown, not $0
    trace(studio, tokens=(9_000_000, 0), when="2000-01-15T00:00:00+00:00")  # another month
    spend = studio.spend_limits.spend()
    assert spend["usd"] == 3.0 and spend["unknown"] == 2
    status = studio.spend_limits.status(None)
    assert status["workspace"] == {
        "limit_usd": None,
        "spent_usd": 3.0,
        "unknown_calls": 2,
        "state": "none",
    }
    assert status["priced"] and status["can_edit"] and status["account"] is None


def test_workspace_limit_warns_then_refuses_new_calls_until_an_owner_lifts_it(studio):
    save(studio, monthly_usd=5, warn_percent=50)
    trace(studio, tokens=(1_000_000, 0))  # $2: under the warning level
    studio.spend_limits.check(None)
    assert studio.spend_limits.status(None)["workspace"]["state"] == "ok"
    assert studio.spend_limits.inbox_items(None) == []
    trace(studio, tokens=(500_000, 0))  # $3: warning
    assert studio.spend_limits.status(None)["workspace"]["state"] == "warning"
    [item] = studio.workbench.inbox.items(None)
    assert item["kind"] == "spend" and item["status"] == "warning"
    assert item["title"] == "Workspace monthly spending: $3.00 of $5.00"
    trace(studio, tokens=(1_000_000, 0))  # $5: reached
    with pytest.raises(SpendLimitReachedError, match=r"limit of \$5\.00 is reached"):
        studio.spend_limits.check(None)
    assert studio.workbench.inbox.items(None)[0]["status"] == "limit reached"
    lifted = studio.spend_limits.override({"enabled": True}, None)
    assert lifted["override"] is True
    studio.spend_limits.check(None)
    assert studio.workbench.inbox.items(None) == []
    studio.spend_limits.override({"enabled": False}, None)
    with pytest.raises(SpendLimitReachedError):
        studio.spend_limits.check(None)


def test_unknown_cost_never_trips_a_limit(studio):
    save(studio, monthly_usd=1)
    for _ in range(5):
        trace(studio, model="vendor/unpriced", tokens=(9_000_000, 9_000_000))
    studio.spend_limits.check(None)
    assert studio.spend_limits.status(None)["workspace"]["unknown_calls"] == 5


def test_settings_are_validated(studio):
    with pytest.raises(ValueError, match="dollar amount"):
        save(studio, monthly_usd=0)
    with pytest.raises(ValueError, match="percentage"):
        save(studio, monthly_usd=5, warn_percent=0)
    with pytest.raises(ValueError, match="team workspaces"):
        save(studio, account_usd=5)
    with pytest.raises(ValueError, match="Refresh"):
        studio.spend_limits.save({"revision": 7, "monthly_usd": 5}, None)
    with pytest.raises(ValueError, match="on or off"):
        studio.spend_limits.override({}, None)


def test_account_limits_stop_only_that_account_and_only_owners_change_them(studio, monkeypatch):
    monkeypatch.setattr(studio, "team", SimpleNamespace(bindings={"ann": "owner", "bo": "builder"}))
    owner, builder = {"nexus_id": "ann", "role": "owner"}, {"nexus_id": "bo", "role": "builder"}
    with pytest.raises(PermissionError, match="owner"):
        save(studio, builder, monthly_usd=50)
    with pytest.raises(PermissionError, match="owner"):
        studio.spend_limits.override({"enabled": True}, builder)
    with pytest.raises(ValueError, match="members"):
        save(studio, owner, accounts={"stranger": 1})
    save(studio, owner, monthly_usd=50, account_usd=2, accounts={"ann": 10})
    trace(studio, owner="bo", tokens=(1_000_000, 0))  # bo: $2, at the default account limit
    trace(studio, owner="ann", tokens=(1_000_000, 0))  # ann: $2 of her own $10
    with pytest.raises(SpendLimitReachedError, match=r"Your monthly spending limit of \$2\.00"):
        studio.spend_limits.check("bo")
    studio.spend_limits.check("ann")
    mine = studio.spend_limits.status(builder)
    assert mine["account"]["state"] == "reached" and not mine["can_edit"]
    assert "accounts" not in mine
    assert studio.spend_limits.status(owner)["accounts"] == {"ann": 10.0}


def test_a_reached_limit_refuses_the_model_call_before_the_provider_runs(studio):
    save(studio, monthly_usd=1)
    trace(studio, tokens=(500_000, 0))  # $1
    called = []

    class Provider:
        async def execute_agent(self, context):
            called.append(context)

    context = SimpleNamespace(
        model_override=None, agent_name="a", prompt="p", metadata={}, parent_id=None
    )
    with pytest.raises(SpendLimitReachedError):
        asyncio.run(studio.observability.invoke(Provider(), context, "r1", {}, "openai"))
    assert called == []
    assert not [
        row for row in studio.records("invocation-traces", limit=None) if row["run_id"] == "r1"
    ]


class _Identity:
    def get_session_and_setup_status(self, session_id):
        return {"exists": False}

    def has_project_access(self, identity, project):
        return True


def test_spending_limit_routes_need_the_owner_role():
    from nexus.core.studio_team import NexusTeamPolicy, TeamAccessError

    policy = NexusTeamPolicy(
        project_key="sample",
        public_url="https://studio.example.test",
        login_url="https://studio.example.test/login?next=/",
        bindings={"ann": "owner", "bo": "builder"},
        manager=_Identity(),
    )
    for route in ("/api/workbench/spendlimits/save", "/api/workbench/spendlimits/override"):
        with pytest.raises(TeamAccessError, match="owner"):
            policy.authorize({"nexus_id": "bo", "role": "builder"}, route)
        policy.authorize({"nexus_id": "ann", "role": "owner"}, route)
    policy.authorize({"nexus_id": "bo", "role": "builder"}, "/api/workbench/spendlimits")


def wait_status(studio, run_id, *statuses):
    import time

    for _ in range(500):
        run = studio.run(run_id)
        if run["status"] in statuses:
            return run
        time.sleep(0.01)
    pytest.fail(f"run stayed {studio.run(run_id)['status']}")


def test_runs_started_after_the_limit_fail_with_the_reason(studio, monkeypatch):
    monkeypatch.setenv("LINK_TEST_TOKEN", "synthetic-link-token-local-only-1234")
    save(studio, monthly_usd=1)
    trace(studio, tokens=(500_000, 0))
    chat = studio.start_run({"task": "Summarize the notes", "provider": "codex"})
    failed = wait_status(studio, chat["id"], "failed", "completed")
    assert failed["status"] == "failed" and "monthly spending limit" in failed["error"]
    linked = studio.catalog.save(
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
    run = studio.start_run(
        {"kind": "external", "external_agent_id": linked["id"], "task": "Triage claim 42"}
    )
    failed = wait_status(studio, run["id"], "failed", "completed")
    assert "monthly spending limit" in failed["error"]


def _approval_workflows():
    agent = {"kind": "agent", "agent_id": "writer", "prompt": "{task}"}
    gate = {"id": "gate", "name": "Gate", "kind": "approval"}
    edges = [
        {"source": "START", "target": "a"},
        {"source": "a", "target": "gate"},
        {"source": "gate", "target": "b"},
    ]
    graph = {
        "nodes": [{"id": "a", "name": "A", **agent}, gate, {"id": "b", "name": "B", **agent}],
        "edges": edges,
    }
    return {
        "yaml": {
            "steps": [
                {"id": "a", "agent_type": "writer"},
                {"id": "b", "agent_type": "writer", "require_human_approval": True},
            ]
        },
        "graph-v1": {"graph": graph},
        "graph-v2": {"graph": {**graph, "version": 2}},
    }


@pytest.mark.parametrize("shape", ["yaml", "graph-v1", "graph-v2"])
def test_spend_after_an_approval_stays_with_the_account_that_started_the_run(tmp_path, shape):
    from nexus.core.models import AgentResult
    from tests.test_studio_team import wait

    class Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            return AgentResult(success=True, output="done")

    service = StudioService(tmp_path, provider_factory=lambda name: Provider())
    try:
        service.save_definition("agents", {"id": "writer", "name": "Writer", "instructions": "x"})
        service.save_definition(
            "workflows", {"id": "w", "name": "W", **_approval_workflows()[shape]}
        )
        run = wait(
            service,
            service.start_run(
                {
                    "kind": "workflow",
                    "workflow_id": "w",
                    "task": "go",
                    "requester_nexus_id": "alice",
                }
            ),
        )
        assert run["status"] == "waiting", run
        done = wait(service, service.graph.resume(run["id"], "approve"))
        assert done["status"] == "completed", done
        owners = [r["owner_id"] for r in service.records("invocation-traces", limit=None)]
        assert owners == ["alice", "alice"]
        assert service.spend_limits.spend()["accounts"].keys() == {"alice"}
    finally:
        service.close()
