"""A step that needs human approval does not start until a person approves it."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nexus.adapters.storage.file import FileStorage
from nexus.core.models import (
    Agent,
    ApprovalGate,
    ApprovalGateType,
    StepStatus,
    Workflow,
    WorkflowState,
    WorkflowStep,
)
from nexus.core.workflow import WorkflowDefinition, WorkflowEngine
from nexus.plugins.builtin.workflow_state_engine_plugin import WorkflowStateEnginePlugin


def step(num, name, *, gated=False, retries=0, **kwargs):
    agent = Agent(name=f"agent-{name}", display_name=name, description="", max_retries=retries)
    return WorkflowStep(
        step_num=num, name=name, agent=agent, prompt_template="x",
        require_human_approval=gated, **kwargs,
    )


@pytest.fixture
def storage(tmp_path):
    return FileStorage(tmp_path)


async def started(storage, *steps, **options):
    engine = WorkflowEngine(storage, **options)
    await engine.create_workflow(
        Workflow(
            id="wf", name="wf", version="1", steps=list(steps),
            metadata={"issue_number": "12", "project": "demo"},
        )
    )
    await engine.start_workflow("wf")
    return engine


async def audit(engine, event_type):
    return [e.data for e in await engine.get_audit_log("wf") if e.event_type == event_type]


async def test_the_workflow_stops_in_front_of_the_step_until_it_is_approved(storage):
    asked, moved = [], []

    async def ask(_workflow, waiting):
        asked.append(waiting.name)

    async def move(_workflow, following, outputs):
        moved.append((following.name, outputs))

    engine = await started(
        storage, step(1, "build"), step(2, "deploy", gated=True), step(3, "close"),
        on_approval_required=ask, on_step_transition=move,
    )
    held = await engine.complete_step("wf", 1, {"value": "built"})
    assert held.state == WorkflowState.PAUSED and held.current_step == 2
    assert held.steps[1].status == StepStatus.PENDING and held.steps[1].started_at is None
    assert held.pending_approval["step_name"] == "deploy"
    assert (asked, moved) == (["deploy"], [])
    assert await engine.get_runnable_steps("wf") == []

    # Nothing else moves it on: no answer keeps it waiting.
    with pytest.raises(ValueError, match="waits for human approval"):
        await engine.resume_workflow("wf")
    early = await engine.complete_step("wf", 2, {"value": "sneaky"})
    assert early.completion_ignored and early.steps[1].status == StepStatus.PENDING
    with pytest.raises(ValueError, match="Step 1 is not waiting"):
        await engine.approve_step("wf", "ann", step_num=1)

    running = await engine.approve_step("wf", "ann", step_num=2)
    assert running.state == WorkflowState.RUNNING and running.pending_approval is None
    assert running.steps[1].status == StepStatus.RUNNING
    assert moved == [("deploy", {"value": "built"})]
    assert (await audit(engine, "APPROVAL_GRANTED"))[0]["approved_by"] == "ann"
    with pytest.raises(ValueError, match="not waiting for approval"):
        await engine.approve_step("wf", "ann", step_num=2)

    await engine.complete_step("wf", 2, {})
    done = await engine.complete_step("wf", 3, {})
    assert done.state == WorkflowState.COMPLETED and asked == ["deploy"]


async def test_deny_stops_the_workflow_and_records_who_and_why(storage):
    engine = await started(storage, step(1, "deploy", gated=True), step(2, "close"))
    stopped = await engine.deny_step("wf", "bo", "Too risky", step_num=1)
    assert stopped.state == WorkflowState.CANCELLED and stopped.pending_approval is None
    assert stopped.steps[0].error == "Denied by bo: Too risky"
    record = (await audit(engine, "APPROVAL_DENIED"))[0]
    assert (record["denied_by"], record["reason"]) == ("bo", "Too risky")
    with pytest.raises(ValueError):
        await engine.approve_step("wf", "ann")
    reloaded = await engine.get_workflow("wf")
    assert reloaded.steps[0].status == StepStatus.SKIPPED


async def test_the_wait_survives_a_restart_and_a_cancel_ends_it(storage):
    await started(storage, step(1, "deploy", gated=True))
    engine = WorkflowEngine(storage)
    assert (await engine.get_workflow("wf")).pending_approval["step_num"] == 1
    assert (await engine.cancel_workflow("wf")).pending_approval is None


async def test_a_retry_runs_under_the_approval_it_already_has(storage):
    asked = []

    async def ask(_workflow, waiting):
        asked.append(waiting.name)

    engine = await started(
        storage, step(1, "deploy", gated=True, retries=1), on_approval_required=ask
    )
    await engine.approve_step("wf", "ann")
    retried = await engine.complete_step("wf", 1, {}, error="network")
    assert retried.steps[0].status == StepStatus.PENDING and retried.state == WorkflowState.RUNNING
    done = await engine.complete_step("wf", 1, {})
    assert done.state == WorkflowState.COMPLETED and asked == ["deploy"]


async def test_a_step_finished_during_a_pause_still_stops_at_the_next_gate(storage):
    engine = await started(storage, step(1, "build"), step(2, "deploy", gated=True))
    await engine.pause_workflow("wf")
    await engine.complete_step("wf", 1, {})
    resumed = await engine.resume_workflow("wf")
    assert resumed.state == WorkflowState.PAUSED and resumed.pending_approval["step_num"] == 2


async def test_merge_gates_and_engines_that_gate_themselves_do_not_pause(storage, tmp_path):
    merge = ApprovalGate(gate_type=ApprovalGateType.PR_MERGE, required=True)
    deploy = ApprovalGate(gate_type=ApprovalGateType.DEPLOYMENT, required=True)
    assert not step(1, "a", approval_gates=[merge]).needs_human_approval
    assert step(1, "a", approval_gates=[merge, deploy]).needs_human_approval
    engine = await started(storage, step(1, "a", approval_gates=[merge]))
    assert (await engine.get_workflow("wf")).state == WorkflowState.RUNNING
    other = await started(
        FileStorage(tmp_path / "other"), step(1, "a", gated=True), enforce_approvals=False
    )
    assert (await other.get_workflow("wf")).state == WorkflowState.RUNNING


# Definitions


def definition(**extra):
    steps = [{"id": name, "agent_type": name} for name in ("build", "deploy")]
    return {"name": "Demo", "steps": steps, **extra}


@pytest.mark.parametrize(
    "rule",
    [
        {"require_approval_for": ["deploy"]},
        {"monitoring": {"human_approval_gates": [{"before": "deploy"}]}},
    ],
)
def test_a_definition_names_the_steps_that_need_approval(rule):
    workflow = WorkflowDefinition.from_dict(definition(**rule))
    assert [s.needs_human_approval for s in workflow.steps] == [False, True]


def test_an_unknown_step_name_is_reported(caplog):
    rule = {"monitoring": {"human_approval_gates": [{"before": "create_pr"}]}}
    with caplog.at_level(logging.WARNING):
        workflow = WorkflowDefinition.from_dict(definition(**rule))
    assert not any(s.needs_human_approval for s in workflow.steps)
    assert "create_pr" in caplog.text


@pytest.mark.parametrize(
    ("tier", "gated"),
    [("full", ["compliance", "deploy"]), ("shortened", ["deploy"]), ("fast-track", ["deploy"])],
)
def test_the_enterprise_example_waits_before_deploy(tier, gated):
    workflow = WorkflowDefinition.from_yaml(
        "examples/workflows/enterprise_workflow.yaml", workflow_type=tier
    )
    assert [s.name for s in workflow.steps if s.needs_human_approval] == gated


# The bot


def bot_plugin(storage, sent):
    return WorkflowStateEnginePlugin(
        {
            "storage": storage,
            "storage_dir": str(storage.base_path),
            "issue_to_workflow_id": lambda issue: "wf" if issue == "12" else None,
            "notify_approval_required": lambda **values: sent.append(values) or True,
        }
    )


async def test_the_bot_asks_once_and_can_repeat_the_question(storage):
    sent = []
    plugin = bot_plugin(storage, sent)
    engine = plugin._get_engine()
    await engine.create_workflow(
        Workflow(
            id="wf", name="wf", version="1", steps=[step(1, "a"), step(2, "deploy", gated=True)],
            metadata={"issue_number": "12", "project": "demo"},
        )
    )
    await engine.start_workflow("wf")
    await engine.complete_step("wf", 1, {})
    assert [(s["issue_number"], s["step_num"], s["project"]) for s in sent] == [("12", 2, "demo")]
    status = await plugin.get_workflow_status("12")
    assert status["pending_approval"]["step_name"] == "deploy"
    assert await plugin.repeat_approval_request("12") and len(sent) == 2
    # Restarting at the gated step asks again instead of starting it.
    assert await plugin.approve_step("12", "ann", step_num=1) is False
    assert await plugin.approve_step("12", "ann", step_num=2) is True
    assert await plugin.repeat_approval_request("12") is False


async def test_going_back_to_a_gated_step_asks_again(storage):
    sent = []
    plugin = bot_plugin(storage, sent)
    engine = plugin._get_engine()
    await engine.create_workflow(
        Workflow(
            id="wf", name="wf", version="1", steps=[step(1, "deploy", gated=True), step(2, "b")],
            metadata={"issue_number": "12", "project": "demo"},
        )
    )
    await engine.start_workflow("wf")
    await plugin.approve_step("12", "ann")
    await plugin.reset_to_agent_for_issue("12", "agent-deploy")
    assert len(sent) == 1 and (await engine.get_workflow("wf")).state == WorkflowState.RUNNING
    await engine.complete_step("wf", 1, {})
    await plugin.reset_to_agent_for_issue("12", "agent-deploy")
    assert (await engine.get_workflow("wf")).state == WorkflowState.PAUSED and len(sent) == 2


def test_no_agent_starts_while_a_step_waits(monkeypatch):
    from nexus.core.runtime import agent_launcher

    waiting = {"pending_approval": {"step_num": 2, "step_name": "deploy"}}
    monkeypatch.setattr(agent_launcher, "_resolve_issue_workflow_status", lambda _url: waiting)
    result = agent_launcher.invoke_ai_agent(
        agents_dir="/missing", workspace_dir="/missing", tier_name="full", agent_type="deployer",
        issue_url="https://github.com/o/r/issues/12", task_content="x",
    )
    assert result == (None, "approval-required")


@pytest.fixture
def press(monkeypatch):
    from nexus.core.handlers import callback_command_handlers as handlers

    launched = []
    monkeypatch.setattr(
        "nexus.core.runtime.agent_launcher.launch_next_agent",
        lambda **values: launched.append(values) or (77, "codex"),
    )
    plugin = SimpleNamespace(
        approve_step=AsyncMock(return_value=True),
        deny_step=AsyncMock(return_value=True),
        get_workflow_status=AsyncMock(return_value={"current_agent_type": "deployer"}),
    )

    async def run(data):
        ctx = SimpleNamespace(
            user_id="5", client=SimpleNamespace(name="telegram"),
            query=SimpleNamespace(message_id="1", action_data=data),
            answer_callback_query=AsyncMock(), edit_message_text=AsyncMock(),
        )
        deps = SimpleNamespace(
            logger=logging.getLogger("test"), action_handlers={},
            get_workflow_state_plugin=lambda **_: plugin, workflow_state_plugin_kwargs={},
            requester_context_builder=lambda user: {"nexus_id": f"person-{user}"},
            get_repo=lambda project: f"o/{project}",
        )
        await handlers.inline_keyboard_handler(ctx, deps)
        return ctx.edit_message_text.await_args.kwargs

    return SimpleNamespace(run=run, plugin=plugin, launched=launched)


async def test_approve_records_the_person_and_starts_the_agent(press):
    reply = await press.run("wfapprove_12_4|demo")
    press.plugin.approve_step.assert_awaited_once_with("12", "person-5", step_num=4)
    assert press.launched[0]["issue_number"] == "12"
    assert press.launched[0]["next_agent"] == "deployer"
    assert "Approved step 4 of issue #12" in reply["text"]


async def test_deny_asks_for_a_reason_first(press):
    question = await press.run("wfdeny_12_4|demo")
    press.plugin.deny_step.assert_not_awaited()
    choices = [button.callback_data for row in question["buttons"] for button in row]
    assert "wfdeny_12_4_risky|demo" in choices and all(len(c.encode()) <= 64 for c in choices)
    reply = await press.run("wfdeny_12_4_risky|demo")
    press.plugin.deny_step.assert_awaited_once_with(
        "12", "person-5", reason="Too risky", step_num=4
    )
    assert "stopped" in reply["text"] and press.launched == []


async def test_an_old_button_changes_nothing(press):
    press.plugin.approve_step.return_value = False
    reply = await press.run("wfapprove_12_4|demo")
    assert "not waiting for approval any more" in reply["text"] and press.launched == []
    assert "not valid" in (await press.run("wfapprove_12|demo"))["text"]


async def test_a_gated_step_of_a_parallel_group_waits_while_its_sibling_runs(storage):
    engine = await started(
        storage,
        step(1, "a", parallel_with=["b"]),
        step(2, "b", gated=True, parallel_with=["a"]),
        step(3, "c"),
    )
    assert await engine.get_runnable_steps("wf") == []  # Otherwise b would be offered.
    early = await engine.complete_step("wf", 2, {})
    assert early.completion_ignored == "the step waits for human approval"
    held = await engine.complete_step("wf", 1, {})
    assert held.pending_approval["step_name"] == "b" and held.steps[2].status == StepStatus.PENDING
    await engine.approve_step("wf", "ann")
    assert (await engine.complete_step("wf", 2, {})).current_step == 3


async def test_a_loop_back_to_a_gated_step_asks_again(storage):
    routes = [
        {"when": "check.verdict == 'redo'", "goto": "deploy"},
        {"default": True, "goto": "done"},
    ]
    engine = await started(
        storage,
        step(1, "deploy", gated=True),
        step(2, "check"),
        step(3, "route", routes=routes),
        step(4, "done"),
    )
    await engine.approve_step("wf", "ann")
    await engine.complete_step("wf", 1, {})
    again = await engine.complete_step("wf", 2, {"verdict": "redo"})
    assert again.pending_approval["step_name"] == "deploy"
    assert again.steps[0].status == StepStatus.PENDING
