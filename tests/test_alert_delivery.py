"""An alert counts as delivered only when a chat channel accepted it."""

import asyncio
import importlib

import pytest

from nexus.core import config
from nexus.core.events import EventBus, SystemAlert
from nexus.core.integrations import notifications
from nexus.core.orchestration import nexus_core_helpers
from nexus.plugins.builtin.telegram_event_handler_plugin import TelegramEventHandler
from nexus.plugins.builtin.telegram_notification_plugin import TelegramNotificationPlugin


@pytest.fixture
def telegram(monkeypatch):
    """The real handler on a real bus; only the HTTP call to Telegram is replaced."""
    bus = EventBus()
    handler = TelegramEventHandler({"bot_token": "t", "chat_id": "1"})
    handler.attach(bus)
    state = {"accepts": True, "posts": []}

    def post(method, payload, **kwargs):
        state["posts"].append(payload["chat_id"])
        return {"ok": True} if state["accepts"] else None

    monkeypatch.setattr(handler._telegram, "_post", post)
    monkeypatch.setattr(nexus_core_helpers, "get_event_bus", lambda: bus)
    monkeypatch.setattr(notifications, "_ALERT_DEDUP_CACHE", {})
    return state


def test_a_refused_alert_is_not_reported_or_remembered_as_sent(telegram):
    telegram["accepts"] = False
    assert notifications.emit_alert("x", dedup_key="k") is False
    telegram["accepts"] = True
    assert notifications.emit_alert("x", dedup_key="k") is True
    attempts = len(telegram["posts"])
    assert notifications.emit_alert("x", dedup_key="k") is True  # a duplicate is not sent again
    assert len(telegram["posts"]) == attempts


def test_a_refused_alert_sent_from_a_running_loop_can_be_sent_again(telegram):
    telegram["accepts"] = False

    async def send():
        notifications.emit_alert("x", dedup_key="k")
        await asyncio.sleep(0.05)
    asyncio.run(send())
    telegram["accepts"] = True
    attempts = len(telegram["posts"])
    assert notifications.emit_alert("x", dedup_key="k") is True
    assert len(telegram["posts"]) == attempts + 1


@pytest.mark.parametrize("results, refused", [
    ([True], False), ([False], True), ([False, True], False), ([None], False), ([], False), ([None, False], True),
    ([RuntimeError("x")], True)])
def test_one_accepting_channel_is_enough(results, refused):
    assert notifications._alert_refused(results) is refused


def test_the_bus_returns_what_handlers_answer():
    bus = EventBus()
    bus.subscribe("system.alert", lambda event: True)

    async def other(event):
        return False
    bus.subscribe("system.alert", other)
    assert sorted(asyncio.run(bus.emit(SystemAlert(message="x")))) == [False, True]


def test_no_chat_id_is_missing_not_the_word_none():
    assert TelegramNotificationPlugin({"bot_token": "t", "chat_id": None}).send_message_sync("x") is False
    assert TelegramNotificationPlugin({"bot_token": "t", "chat_id": None}).chat_id == ""


@pytest.mark.parametrize("chat, users, expected", [("", "5,6", 5), ("-100", "5,6", "-100"), ("", "", None)])
def test_the_alert_chat_has_its_own_setting(monkeypatch, chat, users, expected):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", users)
    try:
        assert importlib.reload(config).TELEGRAM_CHAT_ID == expected
    finally:
        monkeypatch.undo()
        importlib.reload(config)
