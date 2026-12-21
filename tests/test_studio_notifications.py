import json
import time
from datetime import UTC, datetime, timedelta

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_notifications import StudioNotifications


@pytest.fixture
def setup(tmp_path, monkeypatch):
    studio = StudioService(tmp_path)
    config = tmp_path / "notification-rules.json"
    data = {"type": "slack", "enabled": True, "channel": "C01", "actions": ["send"]}
    record = {"revision": 1, "data": data}
    sent = []

    async def send(connector_id, payload, **kwargs):
        assert connector_id == "ops"
        assert kwargs["approved"] is True and kwargs["expected_data"] == data
        sent.append(payload["arguments"]["text"])
        return "123"

    monkeypatch.setattr(studio.catalog, "get", lambda kind, identity: record)
    monkeypatch.setattr(studio.connections, "execute", send)
    studio.notifications = StudioNotifications(studio, rules_path=config)
    yield studio, config, sent, record
    studio.close()


def write(config, identity, **specific):
    rule = {"mode": "preview", "connector_id": "ops", "connector_revision": 1, "channel": "C01"}
    config.write_text(json.dumps({identity: {**rule, **specific}}))


def test_notify_workflow_and_failure_fallback(setup):
    studio, config, sent, _ = setup
    spec = studio.save_definition(
        "workflows",
        {
            "name": "Dev check",
            "graph": {
                "version": 2,
                "nodes": [{"id": "notify", "kind": "notify", "notification_rule": "dev-result"}],
            },
        },
    )
    write(config, "dev-result", kind="workflow", workflow_id=spec["id"], trigger="step")
    start = datetime.now(UTC) - timedelta(minutes=1)
    studio.notifications.tick(start)
    run = studio.start_run({"kind": "workflow", "workflow_id": spec["id"], "task": "Check"})
    for _ in range(300):
        run = studio.run(run["id"])
        if run["status"] in {"completed", "failed"}:
            break
        time.sleep(0.01)
    assert run["status"] == "completed", run
    assert run["notification_steps"] == ["dev-result"]
    for identity, status in (("skipped-run", "completed"), ("failed-run", "failed")):
        studio._write(
            studio._path("runs", identity),
            {
                "id": identity,
                "status": status,
                "kind": "workflow",
                "workflow_id": spec["id"],
                "created_at": run["created_at"],
                "output": "@channel do not post this",
            },
        )
    studio.notifications.tick()
    studio.notifications.tick()
    deliveries = studio.records("notification-deliveries")
    assert len(deliveries) == 2 and not sent
    assert {d["status"] for d in deliveries} == {"preview"}
    assert any("failed-run" in d["text"] for d in deliveries)
    assert all("@channel" not in d["text"] and "skipped-run" not in d["text"] for d in deliveries)


@pytest.mark.parametrize("channel_type", ["slack", "telegram", "discord"])
def test_live_pin_and_restart_dedup(setup, channel_type):
    studio, config, sent, record = setup
    record["data"]["type"] = channel_type
    channel = {"slack": "C01", "discord": "123456", "telegram": "-100123"}[channel_type]
    record["data"]["channel"] = channel
    write(
        config,
        "dev-result",
        kind="workflow",
        workflow_id="dev",
        trigger="terminal",
        mode="live",
        channel=channel,
    )
    now = datetime.now(UTC)
    studio.notifications.tick(now)
    for identity in ("old", "new"):
        created = now + timedelta(seconds=1 if identity == "new" else -1)
        studio._write(
            studio._path("runs", identity),
            {
                "id": identity,
                "status": "completed",
                "kind": "workflow",
                "workflow_id": "dev",
                "created_at": created.isoformat(),
            },
        )
    studio.notifications.tick(now + timedelta(seconds=2))
    studio.notifications = StudioNotifications(studio, rules_path=config)
    studio.notifications.tick(now + timedelta(seconds=3))
    assert len(sent) == 1 and "new" in sent[0]
    assert studio.records("notification-deliveries")[0]["status"] == "sent"
    record["revision"] = 2
    studio._write(
        studio._path("runs", "later"),
        {
            "id": "later",
            "status": "failed",
            "kind": "workflow",
            "workflow_id": "dev",
            "created_at": (now + timedelta(seconds=4)).isoformat(),
        },
    )
    studio.notifications.tick(now + timedelta(seconds=5))
    assert len(sent) == 1


def test_gcp_requires_two_fresh_buckets_and_survives_restart(setup):
    studio, config, sent, _ = setup
    write(
        config,
        "gcp-cpu",
        kind="gcp",
        target="api-dev",
        metric="cpu_utilization_p95",
        threshold=0.8,
        mode="live",
    )

    class Metrics:
        values = iter([0.9, "stale", 0.8, 0.91, None, 0.93, 0.79])

        def check_metric(self, target, metric, *, end):
            assert (target, metric) == ("api-dev", "cpu_utilization_p95")
            value = next(self.values)
            if value is None:
                return {"status": "no_data"}
            if value == "stale":
                return {
                    "status": "ok",
                    "latest": 0.9,
                    "latest_at": (end - timedelta(minutes=5)).isoformat(),
                }
            return {"status": "ok", "latest": value, "latest_at": end.isoformat()}

    metrics = Metrics()
    start = datetime(2026, 12, 21, 21, tzinfo=UTC)
    for index, expected in enumerate([0, 0, 0, 1, 1, 1, 2]):
        if index in (0, 4):
            studio.notifications = StudioNotifications(
                studio, rules_path=config, monitoring_factory=lambda: metrics
            )
        now = start + timedelta(minutes=5 * index)
        studio.notifications.tick(now)
        studio.notifications.tick(now + timedelta(seconds=5))
        assert len(sent) == expected
    assert "opened" in sent[0] and "recovered" in sent[1]


def test_notify_rejects_agent_destinations(setup):
    studio, _, _, _ = setup
    for extra in ({"notification_rule": {"ref": "input"}}, {"connector_id": "other"}):
        with pytest.raises(ValueError, match="Notify"):
            studio.save_definition(
                "workflows",
                {
                    "name": "Unsafe",
                    "graph": {
                        "version": 2,
                        "nodes": [
                            {"id": "notify", "kind": "notify", "notification_rule": "dev", **extra}
                        ],
                    },
                },
            )


def test_ambiguous_post_is_audited_and_not_retried(setup, monkeypatch):
    studio, config, sent, _ = setup

    async def lost_receipt(*args, **kwargs):
        sent.append("attempt")
        raise TimeoutError

    monkeypatch.setattr(studio.connections, "execute", lost_receipt)
    write(config, "dev-result", kind="workflow", workflow_id="dev", trigger="terminal", mode="live")
    now = datetime.now(UTC)
    studio.notifications.tick(now)
    studio._write(
        studio._path("runs", "one"),
        {
            "id": "one",
            "status": "interrupted",
            "kind": "workflow",
            "workflow_id": "dev",
            "created_at": (now + timedelta(seconds=1)).isoformat(),
        },
    )
    studio.notifications.tick(now + timedelta(seconds=2))
    studio.notifications = StudioNotifications(studio, rules_path=config)
    studio.notifications.tick(now + timedelta(seconds=3))
    assert sent == ["attempt"]
    assert studio.records("notification-deliveries")[0]["status"] == "uncertain"


def test_preview_is_not_replayed_when_enabled(setup):
    studio, config, sent, _ = setup
    args = {"kind": "workflow", "workflow_id": "dev", "trigger": "terminal"}
    write(config, "dev-result", **args)
    now = datetime.now(UTC)
    studio.notifications.tick(now)
    studio._write(
        studio._path("runs", "one"),
        {
            "id": "one",
            "status": "completed",
            "kind": "workflow",
            "workflow_id": "dev",
            "created_at": (now + timedelta(seconds=1)).isoformat(),
        },
    )
    studio.notifications.tick(now + timedelta(seconds=2))
    write(config, "dev-result", mode="live", **args)
    studio.notifications.tick(now + timedelta(seconds=3))
    studio.notifications.tick(now + timedelta(seconds=4))
    assert not sent
    assert [r["status"] for r in studio.records("notification-deliveries")] == ["preview"]
