"""nexus-router plugin alerts reach Telegram once per incident."""

import asyncio

import pytest

alerting = pytest.importorskip("src.alerting")

ALERT = {
    "code": "message",
    "since": "2026-11-24T11:16:45+00:00",
    "count": 2,
    "message": "OpenClaw stopped passing your messages to the router plugin.",
}


@pytest.fixture(autouse=True)
def state_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(alerting, "NEXUS_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


class FakeRouter:
    def __init__(self, payload=None, error=None):
        self.payload, self.error = payload, error

    def diagnostics(self, identity=None):
        if self.error:
            raise self.error
        return self.payload


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(alerting, "emit_alert", lambda message, **kw: messages.append((message, kw)) or True)
    return messages


def use_router(monkeypatch, router):
    monkeypatch.setattr(alerting.RouterClient, "from_env", classmethod(lambda cls, *a, **k: router))


def test_each_incident_is_sent_once(monkeypatch, sent):
    payload = {"openclaw_plugin": {"alerts": [dict(ALERT)]}}
    use_router(monkeypatch, FakeRouter(payload))
    system = alerting.AlertingSystem()
    asyncio.run(system._check_router_plugin())
    asyncio.run(system._check_router_plugin())
    assert len(sent) == 1
    message, options = sent[0]
    assert message.startswith("🧭 Nexus Router") and ALERT["message"] in message
    assert options["severity"] == "warning" and options["dedup_key"] == f"router_plugin:message:{ALERT['since']}"
    # A new failure streak is a new incident.
    payload["openclaw_plugin"]["alerts"][0]["since"] = "2026-11-25T09:00:00+00:00"
    asyncio.run(system._check_router_plugin())
    assert len(sent) == 2


def test_no_router_an_unreachable_one_or_no_alerts_send_nothing(monkeypatch, sent):
    system = alerting.AlertingSystem()
    for router in (None, FakeRouter(error=ConnectionError("down")), FakeRouter({}),
                   FakeRouter({"openclaw_plugin": {"alerts": []}})):
        use_router(monkeypatch, router)
        asyncio.run(system._check_router_plugin())
    assert sent == []


def test_a_refused_alert_is_retried_until_it_is_delivered(monkeypatch):
    use_router(monkeypatch, FakeRouter({"openclaw_plugin": {"alerts": [dict(ALERT)]}}))
    answers, sent = [False, True], []
    monkeypatch.setattr(alerting, "emit_alert", lambda message, **kw: sent.append(message) or answers.pop(0))
    system = alerting.AlertingSystem()
    for _ in range(3):
        asyncio.run(system._check_router_plugin())
    assert len(sent) == 2


def test_a_refused_workflow_alert_does_not_start_the_cooldown(monkeypatch):
    workflow = {"issue_number": "7", "status": "active", "hours_stuck": 3.0}
    answers, sent = [False, True], []
    monkeypatch.setattr(alerting, "emit_alert", lambda message, **kw: sent.append(message) or answers.pop(0))
    system = alerting.AlertingSystem()
    monkeypatch.setattr(system, "_find_stuck_workflows", lambda: [workflow])
    for _ in range(3):
        asyncio.run(system._check_stuck_workflows())
    assert len(sent) == 2


def test_a_restart_does_not_repeat_an_alert(monkeypatch, sent):
    payload = {"openclaw_plugin": {"alerts": [dict(ALERT)]}}
    use_router(monkeypatch, FakeRouter(payload))
    asyncio.run(alerting.AlertingSystem()._check_router_plugin())
    asyncio.run(alerting.AlertingSystem()._check_router_plugin())
    assert len(sent) == 1
    payload["openclaw_plugin"]["alerts"][0]["since"] = "2026-11-25T09:00:00+00:00"
    asyncio.run(alerting.AlertingSystem()._check_router_plugin())
    assert len(sent) == 2


@pytest.mark.parametrize("content", ["", "{", "3", '{"a": 1}'])
def test_an_unreadable_record_repeats_the_alert_instead_of_losing_it(monkeypatch, sent, state_dir, content):
    state_dir.mkdir()
    (state_dir / "router_alerts_sent.json").write_text(content)
    use_router(monkeypatch, FakeRouter({"openclaw_plugin": {"alerts": [dict(ALERT)]}}))
    asyncio.run(alerting.AlertingSystem()._check_router_plugin())
    assert len(sent) == 1


def test_the_alert_is_still_sent_when_the_record_cannot_be_saved(monkeypatch, sent, state_dir):
    state_dir.write_text("a file where the folder should be")
    use_router(monkeypatch, FakeRouter({"openclaw_plugin": {"alerts": [dict(ALERT)]}}))
    system = alerting.AlertingSystem()
    asyncio.run(system._check_router_plugin())
    asyncio.run(system._check_router_plugin())
    assert len(sent) == 1
