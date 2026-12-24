"""Completions apply once, in the right state, one at a time."""

import asyncio
import json
import multiprocessing
import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from nexus.adapters.storage.file import CorruptWorkflowError, FileStorage
from nexus.adapters.storage.locking import WorkflowBusyError, file_lock, process_lock
from nexus.core.models import Agent, StepStatus, Workflow, WorkflowState, WorkflowStep
from nexus.core.workflow import WorkflowEngine, safe_format


def step(num, name, **kwargs):
    agent = Agent(name=f"agent-{name}", display_name=name, description="", max_retries=0)
    return WorkflowStep(step_num=num, name=name, agent=agent, prompt_template="x", **kwargs)


async def started(storage, *steps, **callbacks):
    engine = WorkflowEngine(storage, **callbacks)
    await engine.create_workflow(Workflow(id="wf", name="wf", version="1", steps=list(steps)))
    await engine.start_workflow("wf")
    return engine


def statuses(workflow):
    return [item.status.value for item in workflow.steps]


@pytest.fixture
def storage(tmp_path):
    return FileStorage(tmp_path)


async def test_duplicate_completion_changes_nothing(storage):
    calls = []

    async def on_transition(_workflow, following, _outputs):
        calls.append(following.name)

    engine = await started(
        storage, step(1, "a"), step(2, "b"), step(3, "c"), on_step_transition=on_transition
    )
    first = await engine.complete_step("wf", 1, {"value": "first"})
    assert first.completion_ignored is None
    again = await engine.complete_step("wf", 1, {"value": "second"})
    assert again.completion_ignored == "the step is already completed"
    assert again.steps[0].outputs == {"value": "first"}
    assert statuses(again) == ["completed", "running", "pending"]
    assert calls == ["b"]
    events = [event.event_type for event in await engine.get_audit_log("wf")]
    assert events.count("STEP_COMPLETED") == 1 and events.count("STEP_COMPLETION_IGNORED") == 1


async def test_ended_workflow_ignores_late_results(storage):
    engine = await started(storage, step(1, "a"), step(2, "b"))
    await engine.cancel_workflow("wf")
    late = await engine.complete_step("wf", 1, {"value": 1})
    assert late.state == WorkflowState.CANCELLED
    assert late.completion_ignored == "the workflow is already cancelled"
    assert (await engine.get_workflow("wf")).steps[0].outputs == {}


async def test_steps_that_never_started_cannot_complete(storage):
    engine = WorkflowEngine(storage)
    await engine.create_workflow(
        Workflow(id="wf", name="wf", version="1", steps=[step(1, "a"), step(2, "b"), step(3, "c")])
    )
    with pytest.raises(ValueError, match="has not been started"):
        await engine.complete_step("wf", 1, {})
    await engine.start_workflow("wf")
    with pytest.raises(ValueError, match="Step 3 has not been started"):
        await engine.complete_step("wf", 3, {})


async def test_pause_records_the_result_and_resume_advances(storage):
    calls = []

    async def on_transition(_workflow, following, outputs):
        calls.append((following.name, outputs))

    engine = await started(storage, step(1, "a"), step(2, "b"), on_step_transition=on_transition)
    await engine.pause_workflow("wf")
    paused = await engine.complete_step("wf", 1, {"value": 1})
    assert paused.state == WorkflowState.PAUSED and paused.active_agent_type is None
    assert statuses(paused) == ["completed", "pending"] and calls == []
    resumed = await engine.resume_workflow("wf")
    assert statuses(resumed) == ["completed", "running"]
    assert calls == [("b", {"value": 1})]
    assert statuses(await engine.get_workflow("wf")) == ["completed", "running"]
    # Pausing and resuming without a result in between starts nothing.
    await engine.pause_workflow("wf")
    await engine.resume_workflow("wf")
    assert len(calls) == 1


async def test_last_step_finished_while_paused_completes_on_resume(storage):
    done = []

    async def on_complete(workflow, outputs):
        done.append((workflow.state, outputs))

    engine = await started(storage, step(1, "a"), on_workflow_complete=on_complete)
    await engine.pause_workflow("wf")
    await engine.complete_step("wf", 1, {"value": 1})
    assert done == []
    assert (await engine.resume_workflow("wf")).state == WorkflowState.COMPLETED
    assert done == [(WorkflowState.COMPLETED, {"value": 1})]


@pytest.mark.parametrize("order", [[1, 2, 3], [3, 2, 1], [2, 1, 3], [3, 1, 2]])
async def test_parallel_steps_finish_in_any_order(storage, order):
    engine = await started(
        storage,
        step(1, "a"),
        step(2, "b", parallel_with=["a"]),
        step(3, "c", parallel_with=["a"]),
        step(4, "d"),
    )
    for index, number in enumerate(order):
        workflow = await engine.complete_step("wf", number, {f"out{number}": number})
        assert workflow.completion_ignored is None
        # The step after the group waits for every member.
        assert (workflow.steps[3].status == StepStatus.RUNNING) is (index == 2)
    assert statuses(workflow) == ["completed", "completed", "completed", "running"]
    assert [item.outputs for item in workflow.steps[:3]] == [{"out1": 1}, {"out2": 2}, {"out3": 3}]


class SlowStorage(FileStorage):
    """Yields between the load and the save, like a database backend does."""

    async def load_workflow(self, workflow_id):
        workflow = await super().load_workflow(workflow_id)
        await asyncio.sleep(0.01)
        return workflow


async def test_concurrent_completions_do_not_lose_updates(tmp_path):
    for attempt in range(5):
        storage = SlowStorage(tmp_path / str(attempt))
        engine = await started(storage, step(1, "a"), step(2, "b", parallel_with=["a"]), step(3, "c"))
        await asyncio.gather(
            engine.complete_step("wf", 1, {"value": 1}), engine.complete_step("wf", 2, {"value": 2})
        )
        workflow = await engine.get_workflow("wf")
        assert statuses(workflow) == ["completed", "completed", "running"]
        assert [item.outputs for item in workflow.steps[:2]] == [{"value": 1}, {"value": 2}]


def _complete_in_process(path, number, barrier):
    barrier.wait()
    engine = WorkflowEngine(SlowStorage(path))
    asyncio.run(engine.complete_step("wf", number, {"value": number}))


def test_processes_sharing_a_directory_do_not_lose_updates(tmp_path):
    group = [step(1, "a")] + [step(n, f"s{n}", parallel_with=["a"]) for n in (2, 3, 4)]
    engine = asyncio.run(started(FileStorage(tmp_path), *group, step(5, "end")))
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(4)
    workers = [
        context.Process(target=_complete_in_process, args=(tmp_path, number, barrier))
        for number in (1, 2, 3, 4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
    assert [worker.exitcode for worker in workers] == [0, 0, 0, 0]
    workflow = asyncio.run(engine.get_workflow("wf"))
    assert [item.outputs for item in workflow.steps[:4]] == [{"value": n} for n in (1, 2, 3, 4)]
    assert workflow.steps[4].status == StepStatus.RUNNING


async def test_callbacks_may_complete_further_steps(storage):
    async def on_transition(_workflow, following, _outputs):
        await asyncio.wait_for(
            asyncio.create_task(engine.complete_step("wf", following.step_num, {})), 5
        )

    engine = await started(
        storage, step(1, "a"), step(2, "b"), step(3, "c"), on_step_transition=on_transition
    )
    await engine.complete_step("wf", 1, {})
    assert (await engine.get_workflow("wf")).state == WorkflowState.COMPLETED


async def test_lock_reentry_timeout_and_inherited_tasks(tmp_path):
    for lock in (lambda: file_lock(tmp_path / "x.lock"), lambda: process_lock("x")):
        order = []

        async def later(lock=lock, order=order):
            async with lock():
                order.append("task")

        async with lock():
            async with lock():  # Same call chain: no deadlock.
                order.append("nested")
            pending = asyncio.create_task(asyncio.sleep(0))
            await pending
        task = asyncio.create_task(later())
        await task
        assert order == ["nested", "task"]

        async def wait(lock=lock):
            blocked = lock()
            blocked._timeout = 0.05
            async with blocked:
                pass

        release = lock()._acquire()
        with pytest.raises(WorkflowBusyError):
            await wait()
        release()
        await wait()


async def test_parallel_group_runs_again_in_a_loop(storage):
    engine = await started(
        storage,
        step(1, "a"),
        step(2, "b", parallel_with=["a"]),
        step(3, "c", parallel_with=["a"]),
        step(4, "check", on_success="a"),
    )
    for number in (3, 1, 2, 4):
        workflow = await engine.complete_step("wf", number, {"pass": 1})
    assert workflow.steps[0].status == StepStatus.RUNNING
    workflow = await engine.complete_step("wf", 1, {"pass": 2})
    assert workflow.steps[1].status == StepStatus.RUNNING
    workflow = await engine.complete_step("wf", 2, {"pass": 2})
    # The result of the first pass does not stand in for the second.
    assert workflow.steps[2].status == StepStatus.RUNNING and workflow.steps[2].outputs == {}
    workflow = await engine.complete_step("wf", 3, {"pass": 2})
    assert workflow.steps[3].status == StepStatus.RUNNING


async def test_retry_waits_for_its_backoff(storage):
    engine = await started(storage, step(1, "a", retry=2, initial_delay=30.0), step(2, "b"))
    before = datetime.now(UTC)
    workflow = await engine.complete_step("wf", 1, {}, error="boom")
    assert workflow.steps[0].status == StepStatus.PENDING
    assert workflow.steps[0].retry_at >= before + timedelta(seconds=29)
    assert await engine.get_runnable_steps("wf") == []
    saved = await storage.load_workflow("wf")
    assert saved.steps[0].retry_at == workflow.steps[0].retry_at
    saved.steps[0].retry_at = datetime.now(UTC) - timedelta(seconds=1)
    await storage.save_workflow(saved)
    assert [item.name for item in await engine.get_runnable_steps("wf")] == ["a"]
    workflow = await engine.complete_step("wf", 1, {"value": 1})
    assert workflow.steps[0].retry_at is None and workflow.steps[1].status == StepStatus.RUNNING


async def test_loop_forgets_the_previous_pass_when_a_step_runs_again(storage):
    routes = [
        {"when": "review.verdict == 'approved'", "goto": "deploy"},
        {"default": True, "goto": "develop"},
    ]
    engine = await started(
        storage,
        step(1, "develop"),
        step(2, "review", retry=1, initial_delay=0.001),
        step(3, "route", routes=routes),
        step(4, "deploy"),
    )
    await engine.complete_step("wf", 1, {"status": "draft"})
    await engine.complete_step("wf", 2, {}, error="flaky")
    looped = await engine.complete_step("wf", 2, {"verdict": "changes", "status": "rejected"})
    assert statuses(looped)[0] == "running"
    # Feedback stays readable until the reviewer runs again.
    assert looped.steps[1].outputs["verdict"] == "changes"
    second = await engine.complete_step("wf", 1, {"status": "fixed"})
    review = second.steps[1]
    assert review.status == StepStatus.RUNNING and review.iteration == 1
    assert (review.outputs, review.error, review.retry_count) == ({}, None, 0)
    # A fresh pass has its full retry budget again.
    retried = await engine.complete_step("wf", 2, {}, error="flaky")
    assert retried.state == WorkflowState.RUNNING
    done = await engine.complete_step("wf", 2, {"verdict": "approved"})
    assert done.steps[3].status == StepStatus.RUNNING


async def test_newest_output_wins_over_a_later_step_from_an_earlier_pass(storage):
    engine = WorkflowEngine(storage)
    now = datetime.now(UTC)
    workflow = Workflow(id="wf", name="wf", version="1", steps=[step(1, "a"), step(2, "b")])
    for item, age, status in zip(workflow.steps, (0, 60), ("new", "old"), strict=True):
        item.status = StepStatus.COMPLETED
        item.completed_at = now - timedelta(seconds=age)
        item.outputs = {"status": status}
    context = engine._build_step_context(workflow)
    assert context["status"] == "new" and context["result"] == {"status": "new"}
    assert context["b"] == {"status": "old"}


async def test_condition_that_cannot_be_evaluated_skips_with_a_reason(storage):
    engine = await started(storage, step(1, "a"), step(2, "b", condition="missing == 1"), step(3, "c"))
    workflow = await engine.complete_step("wf", 1, {})
    assert statuses(workflow) == ["completed", "skipped", "running"]
    skipped = [e for e in await engine.get_audit_log("wf") if e.event_type == "STEP_SKIPPED"]
    assert skipped[0].data["reason"] == (
        "Condition could not be evaluated ('missing' is not defined): missing == 1"
    )


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("Fix {task}", "Fix T"),
        ("{{literal}} {task} {unknown}", "{literal} T {unknown}"),
        ("if (x) { run(); — {task}", "if (x) { run(); — T"),
        ("close } then {task}", "close } then T"),
        ('{"a": {"b": 1}} {task}', '{"a": {"b": 1}} T'),
        ('{"a": {"b": 1} {task}', '{"a": {"b": 1} T'),
        ("{ {task.__class__} {task", "{ {task.__class__} {task"),
    ],
)
def test_prompts_may_contain_unbalanced_braces(template, expected):
    assert safe_format(template, {"task": "T"}) == expected


async def test_cleanup_deletes_only_old_workflows(storage):
    for identity in ("old", "new"):
        await storage.save_workflow(Workflow(id=identity, name="x", version="1"))
    aged = time.time() - 40 * 86400
    os.utime(storage.workflows_dir / "old.json", (aged, aged))
    assert await storage.cleanup_old_workflows(30) == 1
    assert [path.name for path in storage.workflows_dir.glob("*.json")] == ["new.json"]


async def test_failed_write_keeps_the_previous_document(storage, monkeypatch):
    workflow = Workflow(id="wf", name="first", version="1")
    await storage.save_workflow(workflow)

    def broken(_payload, handle, **_kwargs):
        handle.write('{"half": ')
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", broken)
    workflow.name = "second"
    with pytest.raises(OSError, match="disk full"):
        await storage.save_workflow(workflow)
    monkeypatch.undo()
    assert (await storage.load_workflow("wf")).name == "first"
    assert [path.name for path in storage.workflows_dir.iterdir()] == ["wf.json"]


async def test_unreadable_workflow_is_not_reported_as_missing(storage):
    assert await storage.load_workflow("absent") is None
    (storage.workflows_dir / "wf.json").write_text('{"id": "wf", ')
    with pytest.raises(CorruptWorkflowError, match="cannot be read"):
        await storage.load_workflow("wf")
