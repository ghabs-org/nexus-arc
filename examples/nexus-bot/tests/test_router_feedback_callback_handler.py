from types import SimpleNamespace

import pytest

from nexus.core.handlers.callback_command_handlers import (
    CallbackHandlerDeps,
    route_feedback_handler,
)


class _Ctx:
    def __init__(self, data: str):
        self.user_id = "42"
        self.query = SimpleNamespace(action_data=data, message_id="901")
        self.edits = []

    async def answer_callback_query(self, text=None):
        return None

    async def edit_message_text(self, message_id=None, text="", buttons=None, **_options):
        self.edits.append({"message_id": message_id, "text": text, "buttons": buttons or []})


async def _press(data: str):
    """Press one button. Returns the chat context and what was submitted to the router."""
    submitted = []

    async def _submit(_ctx, *args):
        submitted.append(args)

    ctx = _Ctx(data)
    deps = CallbackHandlerDeps(
        logger=SimpleNamespace(),
        prompt_issue_selection=None,
        dispatch_command=None,
        get_project_label=None,
        get_repo=None,
        get_direct_issue_plugin=None,
        get_workflow_state_plugin=None,
        workflow_state_plugin_kwargs={},
        action_handlers={},
        report_bug_action=None,
        route_feedback_action=_submit,
    )
    await route_feedback_handler(ctx, deps)
    return ctx, submitted


def _callbacks(ctx):
    return [button.callback_data for row in ctx.edits[-1]["buttons"] for button in row]


@pytest.mark.asyncio
async def test_correct_is_submitted_at_once():
    ctx, submitted = await _press("routefb:ok:dec-1")
    assert submitted == [("dec-1", "ok", None, None)]
    assert not ctx.edits  # The submission answers in the chat itself.


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["routefb:wrong:dec-1", "routefb:back:dec-1:wrong_task"])
async def test_wrong_asks_for_the_task_and_offers_a_way_back(data):
    ctx, submitted = await _press(data)
    assert not submitted and ctx.edits[-1]["text"] == "❌ Step 1/2 — Which task was it?"
    assert "routefb:wrong_task:dec-1:reasoning" in _callbacks(ctx)
    assert "routefb:back:dec-1:initial" in _callbacks(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["fix", "wrong_task"])
async def test_the_chosen_task_leads_to_the_model_question(verdict):
    ctx, submitted = await _press(f"routefb:{verdict}:dec-1:reasoning")
    assert not submitted and ctx.edits[-1]["text"] == "❌ Step 2/2 — Was the model right?"
    assert "routefb:wrong_model:dec-1:reasoning:too_cheap" in _callbacks(ctx)
    assert "routefb:back:dec-1:wrong_task" in _callbacks(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,expected",
    [
        ("reasoning:ok", ("dec-1", "wrong", "reasoning", "ok")),
        ("skip:skip", ("dec-1", "wrong", None, None)),
    ],
)
async def test_the_last_answer_submits_the_correction(answer, expected):
    _ctx, submitted = await _press(f"routefb:wrong_model:dec-1:{answer}")
    assert submitted == [expected]


@pytest.mark.asyncio
async def test_back_to_the_start_restores_the_card(monkeypatch):
    monkeypatch.setattr(
        "nexus.core.telegram.telegram_router_feedback_service.load_feedback_meta_for_ref",
        lambda **_kwargs: None,
    )
    ctx, submitted = await _press("routefb:back:dec-1:initial")
    assert not submitted and ctx.edits[-1]["text"].endswith("Feedback?")
    assert [button.label for row in ctx.edits[-1]["buttons"] for button in row] == [
        "✅ Correct",
        "❌ Wrong",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["routefb:ok", "other:ok:dec-1", "routefb:maybe:dec-1"])
async def test_an_unknown_button_submits_nothing(data):
    ctx, submitted = await _press(data)
    assert not submitted and "Invalid" in ctx.edits[-1]["text"]
