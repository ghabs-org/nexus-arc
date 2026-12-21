from datetime import UTC, datetime

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_run_limits import limits, reserve, settle


@pytest.fixture
def service(tmp_path):
    studio = StudioService(tmp_path)
    yield studio
    studio.close()


def test_operator_bounds_persist_and_reject_unknown_usage(service, monkeypatch):
    monkeypatch.setenv("NEXUS_STUDIO_MAX_FALLBACKS", "0")
    assert limits()["fallbacks"] == 0
    monkeypatch.setenv("NEXUS_STUDIO_MAX_USD", "nan")
    with pytest.raises(ValueError):
        limits()
    for key in ["tokens", "usd", "calls"]:
        policy = {key: 1}
        reserve(service, key, policy)
        settle(service, {"run_id": key}, policy)
        with pytest.raises(ValueError, match=key):
            reserve(service, key, policy)


def test_token_accounting_and_usage_scope(service):
    policy = {"tokens": 10}
    record = {
        "run_id": "job",
        "workflow_id": "wf",
        "agent": "Analyst",
        "provider": "unknown",
        "created_at": datetime.now(UTC).isoformat(),
        "usage": {"total_tokens": 5},
    }
    for i in range(2):
        reserve(service, "job", policy)
        settle(service, record, policy)
        service._write(service._path("invocation-traces", f"call-{i}"), record)
    with pytest.raises(ValueError, match="tokens"):
        reserve(service, "job", policy)
    rows = service.telemetry.summarize_usage()["breakdown"]
    assert {row["name"] for row in rows} == {"Analyst", "wf", "unknown"}
    assert all(row["tokens"] == 10 and row["unknown"] == 2 for row in rows)


def test_passive_health_returns_only_status(service, monkeypatch):
    monkeypatch.setattr(
        service.catalog,
        "list",
        lambda kind: [{"id": "a", "name": "A", "data": {"enabled": False, "secret": "omit"}}],
    )
    assert service.features.get(["connector-health"], {}, None) == {
        "items": [{"id": "a", "name": "A", "issues": ["Disabled"]}]
    }


def test_real_dispatch_stops_before_second_provider_call(tmp_path, monkeypatch):
    from nexus.core.models import AgentResult
    from tests.test_studio_team import wait

    calls = []

    class LocalProvider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            calls.append(context.agent_name)
            return AgentResult(
                success=True, output="done", metadata={"usage": {"total_tokens": 12}}
            )

    monkeypatch.setenv("NEXUS_STUDIO_MAX_TOKENS", "10")
    studio = StudioService(tmp_path, provider_factory=lambda name: LocalProvider())
    try:
        studio.save_definition("agents", {"id": "a", "name": "A", "instructions": "test"})
        studio.save_definition(
            "workflows",
            {
                "id": "budget",
                "name": "Budget",
                "steps": [
                    {"id": key, "agent_type": "a", "prompt_template": "go"}
                    for key in ["one", "two"]
                ],
            },
        )
        run = wait(
            studio, studio.start_run({"kind": "workflow", "workflow_id": "budget", "task": "go"})
        )
        assert run["status"] == "failed"
        assert len(calls) == 1
        assert studio.records("invocation-traces")[0]["workflow_id"] == "budget"
        assert studio.records("run-budgets")[0]["tokens"] == 12
    finally:
        studio.close()


@pytest.mark.asyncio
async def test_tuning_is_scoped_bounded_and_resets(service):
    from nexus.core.studio_insights import diagnose
    tuning = service.readiness_tuning
    key = ("owner", "primary")
    for latency in [0.25, 0.30, 0.35, 0.30, 0.25]:
        tuning.observe(key, latency)
    assert tuning.estimate(key, 10) == (2, 0.3)
    assert tuning.estimate(key, 1)[0] == 1
    assert tuning.estimate(("other", "primary"), 10) == (10, None)

    class Unavailable:
        async def check_availability(self):
            raise TimeoutError

    probes = []
    with pytest.raises(TimeoutError):
        await tuning.check(key, Unavailable(), 10, probes)
    assert tuning.estimate(key, 10) == (10, None)
    findings = diagnose({"readiness_checks": probes}, [], [], [], [])
    assert findings[0]["title"] == "Provider readiness slowdown"
