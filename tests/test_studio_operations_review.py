import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_monitor import probe, tick
from nexus.core.studio_notifications import StudioNotifications
from nexus.core.studio_preflight import rehearse
from nexus.core.trace_context import trace_span
from tests.test_studio_durable import done, options
from tests.test_studio_notifications import write
from tests.test_studio_team import team as hosted_team  # noqa: F401


def save(studio):
    studio.save_definition(
        "workflows",
        {
            "name": "Sample",
            "id": "sample",
            "graph": {
                "version": 2,
                "nodes": [
                    {
                        "id": "classify",
                        "kind": "switch",
                        "cases": [
                            {
                                "condition": {"left": {"ref": "input"}, "op": "gt", "right": 3},
                                "value": "large",
                            }
                        ],
                        "default": "small",
                    },
                    {"id": "pause", "kind": "delay", "delay_seconds": 0},
                ],
                "edges": [{"source": "classify", "target": "pause", "contains": "large"}],
            },
        },
    )


def request():
    return {
        "kind": "workflow",
        "workflow_id": "sample",
        "task": "Check",
        "workflow_input": 4,
        "idempotency_key": "example-request-001",
    }


@pytest.mark.parametrize("sql", [False, True])
def test_submission_race_and_restart(tmp_path, sql):
    def open_service():
        return StudioService(
            tmp_path / "project", state_options=options(tmp_path, workers=1) if sql else None
        )

    studio = open_service()
    try:
        save(studio)
        with ThreadPoolExecutor(4) as pool:
            jobs = list(pool.map(studio.start_run, [request() for _ in range(4)]))
        assert len({job["id"] for job in jobs}) == 1
        assert done(studio, jobs[0])["status"] == "completed"
    finally:
        studio.close()
    studio = open_service()
    try:
        assert studio.start_run(request())["id"] == jobs[0]["id"]
        with pytest.raises(ValueError, match="different inputs"):
            studio.start_run({**request(), "task": "changed"})
        assert len(studio.records("runs")) == 1
    finally:
        studio.close()


def test_rehearsal_resolves_branch_and_does_not_dispatch(tmp_path):
    studio = StudioService(tmp_path)
    try:
        save(studio)
        for value, expected in [(2, "Skipped by branch"), (4, "delay")]:
            result = rehearse(studio, "sample", None, {"input": value})
            assert result["steps"][-1]["reason"] == expected
        assert not studio.records("runs")
        with trace_span() as span:
            run = done(studio, studio.start_run(request()))
        assert studio.execution.snapshot(run["id"], None)["trace_id"] == span.trace_id
        assert run["trace_id"] == span.trace_id
    finally:
        studio.close()


def test_watch_stops_on_revision_change(tmp_path):
    studio = StudioService(tmp_path)
    try:
        sqlite3.connect(tmp_path / "data.db").close()
        c = studio.catalog.save(
            "connectors",
            {"name": "Check", "data": {"type": "sqlite", "enabled": True, "path": "data.db"}},
        )
        assert (
            probe(studio, c["id"], {"mode": "watch", "revision": c["revision"]}, None)["status"]
            == "passed"
        )
        path = studio._path("connector-watches", c["id"])
        studio._write(path, {**studio._read(path), "next": 0})
        studio.catalog.save("connectors", {**c, "data": {**c["data"], "enabled": False}})
        tick(studio)
        assert studio._read(path)["status"] == "stale"
    finally:
        studio.close()


def test_check_reports_a_damaged_database(tmp_path):
    studio = StudioService(tmp_path)
    try:
        (tmp_path / "data.db").write_bytes(b"not a database " * 100)
        c = studio.catalog.save(
            "connectors",
            {"name": "Check", "data": {"type": "sqlite", "enabled": True, "path": "data.db"}},
        )
        result = probe(studio, c["id"], {"mode": "check", "revision": c["revision"]}, None)
        assert result["status"] == "failed"
    finally:
        studio.close()


def test_team_operator_binding_and_privacy(hosted_team, tmp_path, monkeypatch):  # noqa: F811
    studio = hosted_team[0]
    config = tmp_path / "notify.json"
    write(config, "ops", kind="workflow", workflow_id="sample", trigger="terminal", mode="live")
    monkeypatch.setenv("NEXUS_STUDIO_NOTIFICATION_OWNER", "owner")
    record = {
        "revision": 1,
        "data": {
            "type": "slack",
            "enabled": True,
            "channel": "C01",
            "actions": ["send"],
            "credential_scope": "service",
        },
    }
    monkeypatch.setattr(studio.catalog, "get", lambda *a: record)
    posted = []

    async def send(*a, **kwargs):
        posted.append(kwargs["actor"])
        return True

    monkeypatch.setattr(studio.connections, "execute", send)
    worker = studio.notifications = StudioNotifications(studio, rules_path=config)
    start = datetime.now(UTC)
    worker.tick(start)
    studio._write(
        studio._path("runs", "example"),
        {
            "id": "example",
            "status": "failed",
            "workflow_id": "sample",
            "kind": "workflow",
            "created_at": start.isoformat(),
        },
    )
    worker.tick(start + timedelta(seconds=5))
    assert posted == ["owner"]
    with pytest.raises(PermissionError):
        worker.overview(True, {"role": "operator", "nexus_id": "bob"})
    assert (
        worker.overview(True, {"role": "owner", "nexus_id": "owner"})["deliveries"][0]["status"]
        == "sent"
    )
    record["data"]["credential_scope"] = "user"
    assert not worker.overview()["rules"][0]["ready"]


def test_readiness_timeout_falls_back_before_invocation():
    from nexus.core.provider_dispatch import dispatch_with_fallback

    async def slow():
        await asyncio.sleep(10)

    async def ready():
        return True

    async def invoke(provider, name, model):
        assert name == "secondary"
        return "ok"

    result = asyncio.run(
        dispatch_with_fallback(
            [("first", None), ("secondary", None)],
            resolve_provider=lambda name, m: SimpleNamespace(
                check_availability=slow if name == "first" else ready
            ),
            invoke_provider=invoke,
            availability_timeout=0.01,
        )
    )
    assert result.result == "ok" and result.attempts[0]["reason"] == "probe timeout"


def test_cross_process_notification_outbox(tmp_path, monkeypatch):
    cfg = tmp_path / "rules.json"
    write(cfg, "ops", kind="workflow", workflow_id="sample", trigger="terminal")
    monkeypatch.setenv("NEXUS_STUDIO_NOTIFICATION_RULES_FILE", str(cfg))
    reader = StudioService(tmp_path / "project", state_options=options(tmp_path))
    writer = StudioService(tmp_path / "project", state_options=options(tmp_path))
    try:
        record = {
            "revision": 1,
            "data": {"type": "slack", "enabled": True, "channel": "C01", "actions": ["send"]},
        }
        monkeypatch.setattr(reader.catalog, "get", lambda *a: record)
        start = datetime.now(UTC)
        reader.notifications.tick(start)
        with writer.lock:
            writer._write(
                writer._path("runs", "example"),
                {
                    "id": "example",
                    "status": "failed",
                    "workflow_id": "sample",
                    "kind": "workflow",
                    "created_at": start.isoformat(),
                },
            )
        assert len(reader.records("notification-pending")) == 1
        reader.notifications.tick(start + timedelta(seconds=10))
        reader.notifications.tick(start + timedelta(seconds=20))
        assert not reader.records("notification-pending")
        assert len(reader.records("notification-deliveries")) == 1
    finally:
        reader.close()
        writer.close()


def test_interrupted_before_first_checkpoint_can_resume_once(tmp_path, monkeypatch):
    studio = StudioService(tmp_path)
    save(studio)
    with monkeypatch.context() as patch:
        patch.setattr(studio.executor, "submit", lambda *a: None)
        queued = studio.start_run(request())
    studio.close()
    studio = StudioService(tmp_path)
    try:
        plan = studio.retry.describe(queued["id"])
        assert plan["can_retry"]
        selection = {"step_id": plan["steps"][0]["id"], "digest": plan["digest"]}
        result = done(studio, studio.retry.queue(queued["id"], selection))
        assert result["status"] == "completed"
        assert studio.retry.queue(queued["id"], selection)["id"] == queued["id"]
        assert len(studio.records("runs")) == 1
    finally:
        studio.close()


def test_delay_obeys_wall_clock_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_STUDIO_MAX_SECONDS", "1")
    studio = StudioService(tmp_path)
    try:
        studio.save_definition(
            "workflows",
            {
                "name": "Slow",
                "id": "slow",
                "graph": {
                    "version": 2,
                    "nodes": [{"id": "delay", "kind": "delay", "delay_seconds": 5}],
                },
            },
        )
        run = done(
            studio, studio.start_run({"kind": "workflow", "workflow_id": "slow", "task": "wait"})
        )
        assert run["status"] == "failed" and "budget" in run["error"]
    finally:
        studio.close()


def test_mocked_approval_and_map_do_not_invoke_tools(tmp_path):
    studio = StudioService(tmp_path)
    try:
        studio.save_definition(
            "workflows",
            {
                "name": "Map",
                "id": "batch",
                "graph": {
                    "version": 2,
                    "nodes": [
                        {"id": "approve", "kind": "approval"},
                        {
                            "id": "each",
                            "kind": "map",
                            "items": {"ref": "input"},
                            "body": {
                                "version": 2,
                                "nodes": [
                                    {
                                        "id": "count",
                                        "kind": "tool",
                                        "tool_id": "text:wordcount",
                                        "kwargs": {"text": {"ref": "input"}},
                                    }
                                ],
                                "output_mapping": {"ref": "nodes.count"},
                            },
                        },
                    ],
                    "edges": [{"source": "approve", "target": "each"}],
                    "output_mapping": {"ref": "nodes.each"},
                },
            },
        )
        assert "Approval required" in rehearse(studio, "batch", None, {"input": ["x"]})["status"]
        report = rehearse(
            studio,
            "batch",
            None,
            {"input": ["x"], "outputs": {"approve": True, "each/0/count": 42}},
        )
        assert report["output"] == "[42]"
        assert not studio.records("runs") and not studio.records("tool-traces")
    finally:
        studio.close()


def test_sequential_yaml_and_legacy_graph_simulate_without_changes(tmp_path):
    studio = StudioService(tmp_path)
    try:
        studio.save_definition("agents", {"id": "a", "name": "Agent", "instructions": "go"})
        studio.save_definition(
            "workflows",
            {
                "id": "seq",
                "name": "Sequence",
                "steps": [{"id": "one", "agent_type": "a", "prompt_template": "go"}],
            },
        )
        assert rehearse(studio, "seq", None, {"outputs": {"one": "mock"}})["status"] == "Simulated"
        studio.save_definition(
            "workflows",
            {
                "id": "legacy",
                "name": "Original",
                "graph": {
                    "nodes": [{"id": "one", "name": "Wait", "kind": "delay", "delay_seconds": 0}],
                    "edges": [{"source": "START", "target": "one"}],
                },
            },
        )
        assert rehearse(studio, "legacy", None, {})["status"] == "Simulated"
        assert not studio.records("runs")
    finally:
        studio.close()
