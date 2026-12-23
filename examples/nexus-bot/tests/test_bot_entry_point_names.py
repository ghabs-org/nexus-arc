"""Paths of the bot entry points that used names nobody had defined."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock


def test_telegram_error_message_offers_a_bug_report(monkeypatch):
    import telegram_bot

    reply = AsyncMock()

    class Update:
        effective_message = SimpleNamespace(reply_text=reply)

    monkeypatch.setattr(telegram_bot, "Update", Update)
    context = SimpleNamespace(
        error=RuntimeError("boom"), user_data={"pending_issue": "12", "pending_project": "demo"}
    )
    asyncio.run(telegram_bot.telegram_error_handler(Update(), context))
    button = reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == "report_bug_12|demo"


def test_telegram_default_issue_url_uses_the_default_project(monkeypatch):
    import telegram_bot

    monkeypatch.setattr(telegram_bot, "get_default_project", lambda: "demo")
    monkeypatch.setattr(telegram_bot, "_project_issue_url", lambda project, num: f"{project}/{num}")
    assert telegram_bot._default_issue_url("7") == "demo/7"

