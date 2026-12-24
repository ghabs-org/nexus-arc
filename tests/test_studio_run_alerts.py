import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nexus.core.studio import StudioService


@pytest.fixture(params=["files", "sql"])
def studio(request, tmp_path, monkeypatch):
    options = {}
    if request.param == "sql":
        url = os.environ.get("NEXUS_STUDIO_TEST_DATABASE_URL")
        options["state_options"] = {
            "url": url or f"sqlite:///{tmp_path}/state.sqlite",
            "namespace": uuid.uuid4().hex,
        }
    service = StudioService(tmp_path, **options)
    service.sent = []

    async def execute(identity, payload, actor=None, **options):
        assert options["approved"] and payload["action"] == "send"
        service.sent.append((identity, payload["arguments"]["text"]))
        return {"message_id": "1"}

    monkeypatch.setattr(service.connections, "execute", execute)
    connections = [
        {"id": "phone", "name": "My phone",
         "data": {"type": "telegram", "enabled": True, "actions": ["send"], "channel": "1"}},
        {"id": "off", "name": "Off",
         "data": {"type": "telegram", "enabled": False, "actions": ["send"], "channel": "1"}},
        {"id": "git", "name": "Git", "data": {"type": "github", "enabled": True, "actions": ["read"]}},
    ]
    original = service.catalog.list
    monkeypatch.setattr(
        service.catalog,
        "list",
        lambda kind, *a, **k: connections if kind == "connectors" else original(kind, *a, **k),
    )
    service.test_connections = connections
    yield service
    service.close()


def add_run(studio, *, kind="chat", age=600, **values):
    identity = uuid.uuid4().hex
    created = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    studio._write(
        studio._path("runs", identity),
        {"id": identity, "kind": kind, "status": "running", "task": "secret plan", "output": "",
         "provider": "codex", "created_at": created, "updated_at": created, **values},
    )
    return identity


def turn_on(studio, *events):
    revision = studio.run_alerts.status(None)["revision"]
    return studio.run_alerts.save(
        {"revision": revision, "connector_id": "phone",
         "events": list(events or ("approval", "failed", "completed"))}, None
    )


def test_each_event_is_sent_once_without_private_text(studio):
    turn_on(studio)
    done = add_run(studio)
    studio._update_run(done, status="completed", output="secret answer")
    studio._update_run(done, status="completed")
    broken = add_run(studio, kind="workflow", workflow_id="weekly")
    studio._update_run(broken, status="failed", error="secret error")
    waiting = add_run(studio, kind="workflow", workflow_id="deploy")
    gate = [{"id": "g", "name": "Go live"}]
    studio._update_run(waiting, status="waiting", awaiting_approval=gate)
    studio._update_run(waiting, status="waiting", awaiting_approval=gate)
    assert studio.run_alerts.tick() == 3 and studio.run_alerts.tick() == 0
    texts = sorted(text.split("\n")[0] for _, text in studio.sent)
    assert texts == [
        "Conversation finished.",
        "Workflow deploy is waiting for your approval.",
        "Workflow weekly stopped before it finished.",
    ]
    assert not any("secret" in text for _, text in studio.sent)


def test_off_short_cancelled_and_answered_runs_send_nothing(studio):
    studio._update_run(add_run(studio), status="failed")
    turn_on(studio)
    studio._update_run(add_run(studio, age=5), status="completed")
    studio._update_run(add_run(studio), status="cancelled")
    studio._update_run(add_run(studio, kind="knowledge-index"), status="failed")
    answered = add_run(studio, kind="workflow", workflow_id="deploy")
    studio._update_run(answered, status="waiting", awaiting_approval=[{"id": "g", "name": "Go"}])
    studio._update_run(answered, status="running", awaiting_approval=[])
    assert studio.run_alerts.tick() == 0 and not studio.sent
    turn_on(studio, "failed")
    studio._update_run(add_run(studio), status="completed")
    assert not studio.records("run-alert-queue")


def test_a_failed_send_is_not_repeated_and_is_shown(studio, monkeypatch, caplog):
    turn_on(studio)

    async def fail(*args, **options):
        raise ValueError("https://api.telegram.org/botSECRET/sendMessage")

    works = studio.connections.execute
    monkeypatch.setattr(studio.connections, "execute", fail)
    studio._update_run(add_run(studio), status="failed")
    assert studio.run_alerts.tick() == 0 and not studio.records("run-alert-queue")
    assert "could not be confirmed" in studio.run_alerts.status(None)["problem"]
    with pytest.raises(ValueError, match="could not be confirmed"):
        studio.run_alerts.test(None)
    assert "SECRET" not in caplog.text
    monkeypatch.setattr(studio.connections, "execute", works)
    studio._update_run(add_run(studio), status="failed")
    assert studio.run_alerts.tick() == 1 and studio.run_alerts.status(None)["problem"] is None
    assert studio.run_alerts.test(None) == {"sent": True}


def test_old_alerts_are_dropped(studio):
    turn_on(studio)
    studio._update_run(add_run(studio), status="failed")
    row = studio.records("run-alert-queue")[0]
    row["created_at"] = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
    studio._write(studio._path("run-alert-queue", row["id"]), row)
    assert studio.run_alerts.tick() == 0 and not studio.records("run-alert-queue")


def test_settings_are_checked(studio):
    status = studio.run_alerts.status(None)
    assert [item["id"] for item in status["connections"]] == ["phone"]
    assert status["connector_id"] == ""
    for bad in (
        {"connector_id": "off", "events": ["failed"]},
        {"connector_id": "phone", "events": []},
        {"connector_id": "phone", "events": ["everything"]},
        {"connector_id": "phone", "events": ["failed"], "revision": 9},
    ):
        with pytest.raises(ValueError):
            studio.run_alerts.save({"revision": 0, **bad}, None)
    turn_on(studio)
    off = studio.run_alerts.save({"revision": 1, "connector_id": "", "events": []}, None)
    assert off["connector_id"] == ""


def test_a_shared_service_connection_is_for_owners(studio):
    studio.test_connections[0]["data"]["credential_scope"] = "service"

    class Team:
        bindings = {"ada": "owner", "bob": "operator"}

    team, studio.team = studio.team, Team()
    try:
        assert studio.run_alerts._usable("phone", "ada")
        with pytest.raises(PermissionError):
            studio.run_alerts._usable("phone", "bob")
    finally:
        studio.team = team


def test_the_studio_image_can_send_through_every_alert_service():
    dockerfile = (Path(__file__).parents[1] / "Dockerfile.studio").read_text()
    extras = re.search(r"/nexus-arc\[([^\]]+)\]", dockerfile)[1].split(",")
    assert {"telegram", "slack"} <= set(extras)
    assert '"aiohttp' in dockerfile  # Discord sends through aiohttp.


def wait_since(studio, identity, **age):
    path = studio._path("run-alert-reminders", identity)
    row = studio._read(path)
    key = "last" if row.get("last") else "since"
    studio._write(path, {**row, key: (datetime.now(UTC) - timedelta(**age)).isoformat()})


def test_a_waiting_approval_is_repeated_after_hours_and_then_daily(studio):
    turn_on(studio)
    run = add_run(studio, kind="workflow", workflow_id="deploy")
    gate = [{"id": "g", "name": "Go live"}]
    studio._update_run(run, status="waiting", awaiting_approval=gate)
    assert studio.run_alerts.tick() == 1 and studio.run_alerts.tick() == 0
    wait_since(studio, run, hours=5)
    assert studio.run_alerts.tick() == 1 and studio.run_alerts.tick() == 0
    assert studio.sent[-1][1].startswith("Workflow deploy has been waiting for your approval for 5 hours.")
    wait_since(studio, run, hours=20)
    assert studio.run_alerts.tick() == 0
    for _ in range(10):
        if studio.records("run-alert-reminders"):
            wait_since(studio, run, hours=25)
        studio.run_alerts.tick()
    assert len(studio.sent) == 1 + 7  # Then it stops

    studio._update_run(run, status="running", awaiting_approval=[])
    studio._update_run(run, status="waiting", awaiting_approval=gate)
    studio._update_run(run, status="running", awaiting_approval=[])
    studio.run_alerts.tick()
    assert not studio.records("run-alert-reminders")  # Answered


def test_reminders_can_be_changed_or_switched_off(studio):
    assert turn_on(studio)["remind_hours"] == 4
    with pytest.raises(ValueError, match="when to repeat"):
        studio.run_alerts.save(
            {"revision": 1, "connector_id": "phone", "events": ["approval"], "remind_hours": 3}, None
        )
    saved = studio.run_alerts.save(
        {"revision": 1, "connector_id": "phone", "events": ["approval"], "remind_hours": 0}, None
    )
    assert saved["remind_hours"] == 0 and turn_on(studio)["remind_hours"] == 0
    run = add_run(studio, kind="workflow", workflow_id="deploy")
    studio._update_run(run, status="waiting", awaiting_approval=[{"id": "g", "name": "Go"}])
    studio.run_alerts.tick()
    wait_since(studio, run, hours=50)
    assert studio.run_alerts.tick() == 0
