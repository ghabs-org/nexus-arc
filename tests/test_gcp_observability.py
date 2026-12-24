import os
import sys
from datetime import UTC, datetime

import pytest

from nexus.connectors.gcp import ObservabilityConnector

TARGETS = {
    "worker": {
        "project": "example-dev",
        "location": "europe-west1",
        "kind": "gke",
        "cluster": "dev-cluster",
        "namespace": "worker",
        "pod_prefix": "consumer-",
        "container": "main",
        "queue": {
            "metric_type": "custom.googleapis.com/queue/depth",
            "resource_type": "generic_task",
            "metric_labels": {"queue": "test-dev"},
        },
    },
    "api": {
        "kind": "cloud_run",
        "project": "example-dev",
        "location": "europe-west1",
        "service": "api",
    },
}


class FakeResponse:
    status_code = 200

    def __init__(self, value):
        self.value = value

    def json(self):
        return self.value


class FakeSession:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def get(self, **kw):
        self.calls.append(kw)
        return FakeResponse(self.value)


def series(*values):
    return {
        "points": [
            {
                "interval": {"endTime": f"2026-12-21T20:{i * 5:02d}:00Z"},
                "value": {"int64Value": str(v)},
            }
            for i, v in enumerate(values)
        ]
    }


def test_gke_uses_bounded_project_namespace_container_and_queue_filters(monkeypatch):
    end = datetime(2026, 12, 21, 21, tzinfo=UTC)
    monkeypatch.setattr(ObservabilityConnector, "_end", staticmethod(lambda: end))
    session = FakeSession({"timeSeries": [series(4, 6), series(1, 2)]})
    result = ObservabilityConnector(TARGETS, session).check_workload("worker", 30)
    assert result["start"] == "2026-12-21T20:30:00Z"
    assert result["metrics"]["cpu_limit_ratio"]["peak"] == 6
    assert result["metrics"]["queue_backlog"]["change"] == 2
    assert result["metrics"]["restarts"]["total"] == 13
    assert len(session.calls) == 6
    for call in session.calls:
        assert call["url"] == "https://monitoring.googleapis.com/v3/projects/example-dev/timeSeries"
        assert call["allow_redirects"] is False
        assert 'resource.labels.project_id = "example-dev"' in call["params"]["filter"]
    first = session.calls[0]["params"]["filter"]
    assert 'resource.labels.namespace_name = "worker"' in first
    assert 'resource.labels.pod_name = starts_with("consumer-")' in first
    assert 'resource.labels.container_name = "main"' in first
    assert 'metric.labels.queue = "test-dev"' in session.calls[-1]["params"]["filter"]


def test_run_window_comparison_and_5xx_filter():
    session = FakeSession({"timeSeries": [series(3, 5)]})
    result = ObservabilityConnector(TARGETS, session).compare_windows("api", 15)
    assert result["baseline"]["end"] == result["current"]["start"]
    assert result["current"]["metrics"]["requests"]["total"] == 8
    assert len(session.calls) == 14
    assert 'resource.labels.service_name = "api"' in session.calls[0]["params"]["filter"]
    assert 'metric.labels.response_code_class = "5xx"' in session.calls[6]["params"]["filter"]


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({}, "no_data"),
        ({"timeSeries": [series(4, 6)], "nextPageToken": "more"}, "partial"),
        ({"executionErrors": [{"code": 7}]}, "partial"),
    ],
)
def test_incomplete_results_never_become_zero_or_totals(payload, status):
    result = ObservabilityConnector(TARGETS, FakeSession(payload)).check_workload("api", 15)
    assert result["metrics"]["requests"] == {"status": status, "unit": "count"}


def test_rejects_unconfigured_targets_and_invalid_windows_before_network():
    session = FakeSession({})
    conn = ObservabilityConnector(TARGETS, session)
    for target, minutes in [("prod", 60), ("api", 0), ("api", 17), ("api", 365), ("api", True)]:
        with pytest.raises(ValueError):
            conn.check_workload(target, minutes)
    assert not session.calls


@pytest.mark.asyncio
async def test_real_mcp_stdio_entrypoint_lists_tools_and_rejects_unconfigured_target(tmp_path):
    pytest.importorskip("mcp.server.fastmcp")
    import json

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = tmp_path / "targets.json"
    config.write_text(json.dumps(TARGETS))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "nexus.connectors.gcp_mcp"],
        env={**os.environ, "NEXUS_GCP_TARGETS_FILE": str(config)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert {t.name for t in tools} == {"gcp_check_workload", "gcp_compare_windows"}
            assert all(t.annotations.readOnlyHint for t in tools)
            assert (await session.call_tool("gcp_check_workload", {"target": "prod"})).isError


@pytest.mark.asyncio
async def test_nexus_mcp_bridge_reads_synthetic_cloud_run_metrics(tmp_path):
    pytest.importorskip("mcp.server.fastmcp")
    import json

    from nexus.tools.mcp import call_server_tool

    fixture = tmp_path / "fake_cloud_mcp.py"
    fixture.write_text(
        "from nexus.connectors.gcp import ObservabilityConnector\n"
        "from nexus.connectors.gcp_mcp import create_server\n"
        "class Response:\n"
        "    status_code = 200\n"
        f"    def json(self): return {{'timeSeries': [{series(3, 5)!r}]}}\n"
        "class Session:\n"
        "    def get(self, **params): return Response()\n"
        f"create_server(ObservabilityConnector({TARGETS!r}, Session())).run('stdio')\n"
    )
    text = await call_server_tool(
        sys.executable,
        "gcp_check_workload",
        {"target": "api", "minutes": 15},
        args=[str(fixture)],
    )
    assert json.loads(text)["metrics"]["requests"]["total"] == 8


def test_single_alert_metric_reads_only_the_requested_bucket():
    session = FakeSession({"timeSeries": [series(3, 5)]})
    connector = ObservabilityConnector(TARGETS, session)
    end = datetime(2026, 12, 21, 20, 5, tzinfo=UTC)
    metric = connector.check_metric("api", "cpu_utilization_p95", end=end)
    assert metric["latest_at"] == "2026-12-21T20:05:00Z"
    assert len(session.calls) == 1
    params = session.calls[0]["params"]
    assert params["interval.startTime"] == "2026-12-21T20:00:00Z"
    assert params["interval.endTime"] == "2026-12-21T20:05:00Z"
    assert "run.googleapis.com/container/cpu/utilizations" in params["filter"]
    with pytest.raises(ValueError, match="metric is not configured"):
        connector.check_metric("api", "cpu_request_ratio", end=end)
    assert len(session.calls) == 1
