from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nexus.core.handlers.callback_command_handlers import CallbackHandlerDeps, route_feedback_handler
from nexus.core.telegram import telegram_router_feedback_service as feedback_service


class _DummyCtx:
    def __init__(self, *, action_data: str, user_id: str, user_state: dict):
        self.user_id = user_id
        self.user_state = user_state
        self.query = SimpleNamespace(action_data=action_data, message_id="42")
        self.edits: list[dict] = []
        self.answered = 0

    async def answer_callback_query(self, text: str | None = None):
        del text
        self.answered += 1

    async def edit_message_text(self, *, message_id: str, text: str, buttons=None, parse_mode=None):
        self.edits.append(
            {
                "message_id": message_id,
                "text": text,
                "buttons": buttons,
                "parse_mode": parse_mode,
            }
        )


def _deps() -> CallbackHandlerDeps:
    return CallbackHandlerDeps(
        logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
        prompt_issue_selection=lambda *a, **k: None,
        dispatch_command=lambda *a, **k: None,
        get_project_label=lambda value: value,
        get_repo=lambda value: value,
        get_direct_issue_plugin=lambda *a, **k: None,
        get_workflow_state_plugin=lambda *a, **k: None,
        workflow_state_plugin_kwargs={},
        action_handlers={},
        report_bug_action=lambda *a, **k: None,
        route_feedback_action=None,
    )


def test_feedback_token_round_trips_meta(tmp_path):
    store_path = tmp_path / "tokens.json"
    decision_id = "11111111-1111-4111-8111-111111111111"
    meta = {
        "decision_id": decision_id,
        "task_type": "reasoning",
        "selected_model": "openai/gpt-5",
        "source_channel": "telegram",
        "metadata": {"source_message_preview": "older routed turn"},
    }

    feedback_service.register_feedback_token(
        user_id="user-1",
        decision_id=decision_id,
        meta=meta,
        store_path=str(store_path),
    )

    token = feedback_service.decision_token(decision_id)
    assert feedback_service.resolve_feedback_token(
        user_id="user-1",
        decision_ref=token,
        store_path=str(store_path),
    ) == decision_id
    assert feedback_service.load_feedback_meta_for_ref(
        user_id="user-1",
        decision_ref=token,
        store_path=str(store_path),
    ) == meta


def test_load_feedback_meta_for_ref_accepts_uuid_decision_id(tmp_path):
    """UUID decision_id passed as decision_ref should resolve meta via token derivation."""
    store_path = tmp_path / "tokens.json"
    decision_id = "33333333-3333-4333-8333-333333333333"
    meta = {
        "decision_id": decision_id,
        "task_type": "coding",
        "selected_model": "anthropic/claude-opus",
        "source_channel": "telegram",
        "metadata": {"source_message_preview": "uuid ref test turn"},
    }

    feedback_service.register_feedback_token(
        user_id="user-2",
        decision_id=decision_id,
        meta=meta,
        store_path=str(store_path),
    )

    # Passing the full UUID as decision_ref should still return the stored meta.
    assert feedback_service.load_feedback_meta_for_ref(
        user_id="user-2",
        decision_ref=decision_id,
        store_path=str(store_path),
    ) == meta


@pytest.mark.asyncio
async def test_route_feedback_handler_delegates_ok_verdict():
    """Handler parses ``routefb:<verdict>:<decision_id>`` and delegates.

    Token resolution and submission live in the injected
    ``route_feedback_action`` (wired in telegram_bot), not in this module.
    """
    calls: dict = {}

    async def fake_action(ctx, decision_id, verdict, corrected_task=None, model_verdict=None):
        calls.update(
            {
                "decision_id": decision_id,
                "verdict": verdict,
                "corrected_task": corrected_task,
                "model_verdict": model_verdict,
            }
        )

    decision_id = "11111111-1111-4111-8111-111111111111"
    deps = _deps()
    deps.route_feedback_action = fake_action
    ctx = _DummyCtx(
        action_data=f"routefb:ok:{decision_id}",
        user_id="user-1",
        user_state={},
    )

    await route_feedback_handler(ctx, deps)

    assert calls == {
        "decision_id": decision_id,
        "verdict": "ok",
        "corrected_task": None,
        "model_verdict": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("ref_kind", ["token", "legacy_uuid", "token_without_meta"])
async def test_back_from_wrong_restores_initial_feedback_card(tmp_path, monkeypatch, ref_kind):
    user_id = "user-1"
    decision_id = "11111111-1111-4111-8111-111111111111"
    meta = {
        "decision_id": decision_id,
        "task_type": "reasoning",
        "selected_model": "model/proposed",
        "actual_model": "model/actual",
        "shadow_mode": True,
        "metadata": {"source_message_preview": "original_turn"},
    }
    store_path = str(tmp_path / "tokens.json")
    feedback_service.register_feedback_token(
        user_id=user_id,
        decision_id=decision_id,
        meta=None if ref_kind == "token_without_meta" else meta,
        store_path=store_path,
    )
    monkeypatch.setattr(
        feedback_service,
        "load_feedback_meta_for_ref",
        partial(feedback_service.load_feedback_meta_for_ref, store_path=store_path),
    )
    decision_ref = (
        decision_id if ref_kind == "legacy_uuid" else feedback_service.decision_token(decision_id)
    )
    deps = _deps()
    deps.route_feedback_action = AsyncMock()
    ctx = _DummyCtx(
        action_data=f"routefb:wrong:{decision_ref}",
        user_id=user_id,
        user_state={
            feedback_service.PENDING_KEY: {
                "decision_id": "22222222-2222-4222-8222-222222222222",
                "task_type": "coding",
            },
        },
    )

    await route_feedback_handler(ctx, deps)
    ctx.query.action_data = next(
        b.callback_data for row in ctx.edits[-1]["buttons"] for b in row if b.label == "⬅️ Back"
    )
    assert ctx.query.action_data == f"routefb:back:{decision_ref}:initial"
    await route_feedback_handler(ctx, deps)

    restored = ctx.edits[-1]
    original_text, _ = feedback_service.build_feedback_prompt(meta)
    expected_text = (
        "🧭 Routing feedback\nFeedback?" if ref_kind == "token_without_meta" else original_text
    )
    assert restored["text"] == expected_text
    assert restored["message_id"] == "42"
    assert restored["parse_mode"] is None
    assert [(b.label, b.callback_data) for row in restored["buttons"] for b in row] == [
        ("✅ Correct", f"routefb:ok:{decision_ref}"),
        ("❌ Wrong", f"routefb:wrong:{decision_ref}"),
    ]
    assert deps.route_feedback_action.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('task', [*feedback_service.TASK_LABELS, 'skip'])
async def test_back_restores_complete_task_menu_without_submitting(task):
    calls = []

    async def action(*args):
        calls.append(args)

    deps = _deps()
    deps.route_feedback_action = action
    decision_ref = 'abc123def0'
    ctx = _DummyCtx(
        action_data=f'routefb:wrong:{decision_ref}', user_id='user-1', user_state={}
    )
    await route_feedback_handler(ctx, deps)
    original = ctx.edits[-1]
    original_buttons = [button for row in original['buttons'] for button in row]
    assert {b.callback_data.rsplit(':', 1)[-1] for b in original_buttons} >= set(
        feedback_service.TASK_LABELS
    )

    # Follow rendered callbacks, including repeated Back visits.
    for _ in range(2):
        ctx.query.action_data = next(
            b.callback_data for b in original_buttons
            if b.callback_data == f'routefb:wrong_task:{decision_ref}:{task}'
        )
        await route_feedback_handler(ctx, deps)
        assert ctx.edits[-1]['text'].startswith('❌ Step 2/2')
        ctx.query.action_data = next(
            b.callback_data for row in ctx.edits[-1]['buttons'] for b in row
            if b.label == '⬅️ Back'
        )
        await route_feedback_handler(ctx, deps)
        restored = ctx.edits[-1]
        assert restored['text'] == original['text']
        assert [[(b.label, b.callback_data) for b in row] for row in restored['buttons']] == [
            [(b.label, b.callback_data) for b in row] for row in original['buttons']
        ]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient,sent", [("42", True), ("-10042", True), ("lampo", False), ("", False)])
async def test_cards_only_go_to_telegram_chats(monkeypatch, recipient, sent):
    posted = []
    monkeypatch.setattr(feedback_service, "feedback_enabled", lambda *_a, **_k: True)
    monkeypatch.setattr(
        feedback_service, "extract_feedback_meta", lambda *_a, **_k: {"decision_id": "dec-1"}
    )
    monkeypatch.setattr(
        feedback_service,
        "send_feedback_prompt_to_telegram_user",
        lambda **message: posted.append(message["chat_id"]) or (True, "7"),
    )
    monkeypatch.setattr(feedback_service, "store_external_pending_feedback", lambda **_k: None)
    monkeypatch.setattr(feedback_service, "register_feedback_token", lambda **_k: None)

    result = await feedback_service.maybe_send_feedback_prompt_external(
        telegram_user_id=recipient, feedback_config={}, result={}
    )

    assert result is sent
    assert posted == ([recipient] if sent else [])
