import logging
from types import SimpleNamespace

import pytest

from nexus.core.telegram import telegram_bootstrap_ui_service as svc


def test_build_help_text_hides_active_without_local_task_files(monkeypatch):
    monkeypatch.setattr(
        svc,
        "get_storage_capabilities",
        lambda: type("Caps", (), {"local_task_files": False})(),
    )
    text = svc.build_help_text()
    assert "/active" not in text
    # Agent logs do not depend on local task files.
    assert "/logs <project> <issue#>" in text
    assert "/tail <project> <issue#>" in text
    assert "/status [project|all]" in text
    assert "/wfstate <project> <issue#>" in text


def test_build_startup_commands_hides_active_in_db_mode(monkeypatch):
    monkeypatch.setattr(svc, "is_command_visible", lambda command: command != "active")

    class _BotCommand:
        def __init__(self, command, description):
            self.command = command
            self.description = description

    commands = svc.build_startup_commands(bot_command_cls=_BotCommand)
    assert [command.command for command in commands] == ["menu", "chat", "new", "status", "help"]


@pytest.mark.asyncio
@pytest.mark.parametrize("setting,alerts", [("true", 1), ("false", 0)])
async def test_the_tool_check_can_be_off_where_agents_run_elsewhere(monkeypatch, setting, alerts):
    monkeypatch.setenv("NEXUS_STARTUP_TOOL_CHECK", setting)
    sent = []

    async def send_message(**message):
        sent.append(message)

    await svc.check_tool_health(
        application=SimpleNamespace(bot=SimpleNamespace(send_message=send_message)),
        orchestrator=SimpleNamespace(check_tool_available=lambda _tool: False),
        ai_providers=[SimpleNamespace(value="codex")],
        logger=logging.getLogger("test"),
        telegram_chat_id=1,
    )
    assert len(sent) == alerts
