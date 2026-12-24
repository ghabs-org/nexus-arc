"""Tests for the shared provider dispatch core and unified conversation memory core."""

from __future__ import annotations

import asyncio
import time

import pytest

from nexus.core import memory as bot_memory
from nexus.core.conversation_memory import (
    ARC_MEMORY_FORMAT,
    STUDIO_MEMORY_FORMAT,
    session_to_export,
)
from nexus.core.models import AgentResult
from nexus.core.orchestrator import AIOrchestrator
from nexus.core.provider_dispatch import dispatch_with_fallback
from nexus.core.studio import StudioService
from nexus.core.studio_workflow_retry import ProviderLimitError


def _wait(service, run, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = service.run(run["id"])
        if current["status"] not in {"queued", "running"}:
            return current
        time.sleep(0.01)
    pytest.fail(f"Run {run['id']} did not finish in time")


class _StubProvider:
    def __init__(self, name, score=10, available=True, result=None, exc=None):
        self.name = name
        self._score = score
        self._available = available
        self._result = result
        self._exc = exc
        self.calls = 0

    def get_preference_score(self, _task_type):
        return self._score

    async def check_availability(self):
        return self._available

    async def execute_agent(self, _context):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._result or AgentResult(success=True, output=f"from:{self.name}")


def test_dispatch_with_fallback_unavailable_limit_and_error_modes():
    async def run():
        seen_limits = []
        state = {}

        def resolve(name, _model):
            if name == "missing":
                raise ValueError("not configured")
            if name == "offline":
                return _StubProvider("offline", available=False)
            if name == "limited":
                return _StubProvider("limited", exc=ProviderLimitError("rate limited"))
            return _StubProvider("backup", result=AgentResult(success=True, output="ok"))

        outcome = await dispatch_with_fallback(
            [("missing", None), ("offline", None), ("limited", "m1"), ("backup", None)],
            resolve_provider=resolve,
            invoke_provider=lambda p, _n, _m: p.execute_agent(None),
            fallback_on_limit=True,
            on_limit=lambda name: seen_limits.append(name),
            state=state,
        )
        assert outcome.result.output == "ok"
        assert outcome.used == ("backup", None)
        assert seen_limits == ["limited"]
        assert outcome.attempts == [
            {"provider": "missing", "model": None, "reason": "unavailable"},
            {"provider": "offline", "model": None, "reason": "not ready"},
            {"provider": "limited", "model": "m1", "reason": "limit"},
        ]
        assert state["used"] == ("backup", None)

        # fallback_enabled=False stops after primary failed result
        fail_provider = _StubProvider(
            "primary", result=AgentResult(success=False, output="", error="boom")
        )
        ok_provider = _StubProvider("secondary")
        providers = {"primary": fail_provider, "secondary": ok_provider}
        no_fb = await dispatch_with_fallback(
            [("primary", None), ("secondary", None)],
            resolve_provider=lambda n, _m: providers[n],
            invoke_provider=lambda p, _n, _m: p.execute_agent(None),
            fallback_enabled=False,
            fallback_on_error=True,
        )
        assert no_fb.result.success is False
        assert no_fb.last_error == "boom"
        assert ok_provider.calls == 0

        # fallback_on_error=True falls back on failed result and exception
        err_provider = _StubProvider("err", exc=RuntimeError("crash"))
        providers = {"err": err_provider, "secondary": ok_provider}
        with_fb = await dispatch_with_fallback(
            [("err", None), ("secondary", None)],
            resolve_provider=lambda n, _m: providers[n],
            invoke_provider=lambda p, _n, _m: p.execute_agent(None),
            fallback_enabled=True,
            fallback_on_error=True,
        )
        assert with_fb.result.output == "from:secondary"
        assert with_fb.attempts == [{"provider": "err", "model": None, "reason": "error"}]

    asyncio.run(run())


def test_ai_orchestrator_ranking_fallback_and_disabled_fallback(tmp_path):
    primary = _StubProvider(
        "first", score=100, result=AgentResult(success=False, output="", error="failed-first")
    )
    second = _StubProvider("second", score=50, result=AgentResult(success=True, output="ok-second"))
    orch = AIOrchestrator([second, primary], fallback_enabled=True)

    res = asyncio.run(orch.execute("agent", "do work", str(tmp_path), task_type="code_generation"))
    assert res.success is True
    assert res.output == "ok-second"
    assert res.provider_used == "second"
    assert primary.calls == 1 and second.calls == 1

    # When fallback is disabled, exceptions wrap into AgentResult without calling second
    exploding = _StubProvider("boom", score=100, exc=RuntimeError("explode"))
    backup = _StubProvider("backup", score=10)
    orch_no_fb = AIOrchestrator([exploding, backup], fallback_enabled=False)
    res2 = asyncio.run(orch_no_fb.execute("agent", "do work", str(tmp_path)))
    assert res2.success is False
    assert res2.provider_used == "boom"
    assert "explode" in res2.error
    assert backup.calls == 0


def test_studio_invoke_uses_shared_fallback_on_provider_limit(tmp_path):
    class LimitedProvider:
        async def check_availability(self):
            return True

        async def execute_agent(self, _ctx):
            raise ProviderLimitError("quota exceeded")

    class ReadyProvider:
        async def check_availability(self):
            return True

        async def execute_agent(self, _ctx):
            return AgentResult(success=True, output="fallback answer")

    studio = StudioService(
        tmp_path,
        provider_factory=lambda name: LimitedProvider() if name == "codex" else ReadyProvider(),
    )
    try:
        current_controls = studio.workbench.controls(None)
        studio.workbench.save_controls(
            {
                "revision": current_controls["revision"],
                "prompt_budget_enabled": False,
                "max_prompt_chars": 16000,
                "summary_max_chars": 2000,
                "cooldown_seconds": 0,
                "fallback_providers": ["claude-code"],
            },
            None,
        )
        run = _wait(
            studio,
            studio.start_run({"kind": "chat", "provider": "codex", "task": "hello"}),
        )
        assert run["status"] == "completed", run
        assert run["output"] == "fallback answer"
        assert run["fallback_from"] == "codex"
        assert run["attempts"] == [{"provider": "codex", "model": None, "reason": "limit"}]
    finally:
        studio.close()


def test_memory_export_chat_imports_cleanly_into_studio_and_deduplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_memory, "_chat_state_path", lambda: str(tmp_path / "chat_state.json"))
    monkeypatch.setattr(bot_memory, "_chat_metadata_backend", lambda: "filesystem")
    monkeypatch.setattr(bot_memory, "_persist_chat_transcript", lambda: False)
    bot_memory._ephemeral_chat_history.clear()

    chat_id = bot_memory.create_chat(42, title="Telegram Thread")
    bot_memory.append_message(42, "user", "Hi ARC", chat_id=chat_id)
    bot_memory.append_message(42, "assistant", "Hello from bot", chat_id=chat_id)

    history_text = bot_memory.get_chat_history(42, chat_id=chat_id)
    assert "User: Hi ARC" in history_text
    assert "Assistant: Hello from bot" in history_text

    exported = bot_memory.export_chat(42, chat_id=chat_id)
    assert exported["format"] == ARC_MEMORY_FORMAT
    assert exported["conversation"]["title"] == "Telegram Thread"

    studio = StudioService(tmp_path / "studio")
    try:
        first = studio.workbench.memory_sources.import_document(exported, None)
        assert first["already_imported"] is False
        second = studio.workbench.memory_sources.import_document(exported, None)
        assert second["already_imported"] is True
        assert second["id"] == first["id"]

        session = studio.session(first["id"])
        assert session["title"] == "Telegram Thread"
        assert session["messages"] == [
            {"role": "user", "content": "Hi ARC"},
            {"role": "assistant", "content": "Hello from bot"},
        ]

        # Round-trip Studio export through session_to_export
        studio_export = session_to_export(session)
        assert studio_export["format"] == STUDIO_MEMORY_FORMAT
        reimport = studio.workbench.memory_sources.import_document(
            studio_export, None, provenance="studio-roundtrip"
        )
        assert reimport["already_imported"] is False
        assert studio.session(reimport["id"])["messages"] == session["messages"]
    finally:
        bot_memory._ephemeral_chat_history.clear()
        studio.close()
