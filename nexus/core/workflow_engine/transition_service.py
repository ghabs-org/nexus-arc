from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from nexus.core.events import NexusEvent, StepSkipped, StepStarted
from nexus.core.models import StepStatus, Workflow, WorkflowState, WorkflowStep
from nexus.core.workflow_engine.condition_eval import condition_error

FINISHED_STEP_STATUSES = frozenset(
    {StepStatus.COMPLETED, StepStatus.SKIPPED, StepStatus.FAILED}
)


def resolve_route_target(
    *,
    workflow: Workflow,
    router_step: WorkflowStep,
    context: dict[str, Any],
    evaluate_condition: Callable[[str | None, dict[str, Any], bool], bool],
    find_step_by_name: Callable[[Workflow, str], WorkflowStep | None],
) -> WorkflowStep | None:
    """Evaluate a router step and return the matched target step."""
    default_target: str | None = None
    for route in router_step.routes:
        when: str | None = route.get("when")
        target_name: str | None = route.get("goto") or route.get("then")
        is_default: bool = bool(route.get("default")) and not when
        if is_default:
            default_val = route.get("default")
            default_target = target_name or (default_val if isinstance(default_val, str) else None)
            continue
        if when and target_name and evaluate_condition(when, context, False):
            return find_step_by_name(workflow, target_name)
    if default_target:
        return find_step_by_name(workflow, default_target)
    return None


def reset_step_for_goto(step: WorkflowStep, *, max_loop_iterations: int) -> None:
    """Reset a step for goto/loop re-execution with loop-iteration guard."""
    if step.iteration >= max_loop_iterations:
        raise RuntimeError(
            f"Step '{step.name}' has been re-activated {step.iteration} times "
            f"(limit {max_loop_iterations}). Aborting to prevent infinite loop."
        )
    reset_step_for_reentry(step)


def reset_step_for_reentry(step: WorkflowStep) -> None:
    """Forget the previous pass of a step that a loop is about to run again."""
    step.iteration += 1
    step.status = StepStatus.PENDING
    step.started_at = None
    step.completed_at = None
    step.error = None
    step.outputs = {}
    step.retry_count = 0
    step.retry_at = None


def in_parallel_group(step: WorkflowStep, other: WorkflowStep) -> bool:
    """Whether two steps are declared to run alongside each other."""
    return (
        step.name in other.parallel_with
        or other.name in step.parallel_with
        or bool(set(step.parallel_with) & set(other.parallel_with))
    )


def _finished_alongside(workflow: Workflow, step: WorkflowStep, sibling: WorkflowStep) -> bool:
    """Whether a parallel *sibling* of *step* already finished in this pass."""
    if sibling.status != StepStatus.COMPLETED or not in_parallel_group(step, sibling):
        return False
    # The first step of the group opens each pass. A sibling that finished before
    # that still holds the result of an earlier loop.
    group = [item for item in workflow.steps if item is step or in_parallel_group(step, item)]
    opened = min(group, key=lambda item: item.step_num).started_at
    return opened is None or sibling.completed_at is None or sibling.completed_at >= opened


def _skip_reason(condition: str | None, context: dict[str, Any]) -> str:
    problem = condition_error(condition, context)
    if problem:
        return f"Condition could not be evaluated ({problem}): {condition}"
    return f"Condition evaluated to False: {condition}"


@dataclass
class SuccessTransitionOutcome:
    activated_step: WorkflowStep | None = None
    held_step: WorkflowStep | None = None  # Next, but a person must approve it first
    goto_reset_error: str | None = None


async def advance_after_success(
    *,
    workflow: Workflow,
    workflow_id: str,
    completed_step: WorkflowStep,
    build_step_context: Callable[[Workflow], dict[str, Any]],
    find_step_by_name: Callable[[Workflow, str], WorkflowStep | None],
    reset_step_for_goto: Callable[[WorkflowStep], None],
    resolve_route: Callable[[Workflow, WorkflowStep, dict[str, Any]], WorkflowStep | None],
    evaluate_condition: Callable[[str | None, dict[str, Any]], bool],
    emit: Callable[[NexusEvent], Awaitable[None]],
    audit: Callable[[str, str, dict], Awaitable[None]],
    needs_approval: Callable[[WorkflowStep], bool] = lambda _step: False,
) -> SuccessTransitionOutcome:
    """Advance workflow state after a successful step completion."""
    outcome = SuccessTransitionOutcome()

    context = build_step_context(workflow)
    next_step: WorkflowStep | None = None
    if completed_step.on_success:
        next_step = find_step_by_name(workflow, completed_step.on_success)
        if next_step is not None and next_step.status != StepStatus.PENDING:
            try:
                reset_step_for_goto(next_step)
            except RuntimeError as exc:
                outcome.goto_reset_error = str(exc)
                return outcome

    if next_step is None:
        next_step = workflow.get_next_step()

    while next_step:
        if _finished_alongside(workflow, completed_step, next_step):
            workflow.current_step = next_step.step_num
            next_step = workflow.get_next_step()
            continue

        if next_step.status in FINISHED_STEP_STATUSES:
            # A goto went back past this step. Its old outputs, error and spent
            # retries belong to the previous pass.
            reset_step_for_reentry(next_step)

        if next_step.routes:
            next_step.status = StepStatus.SKIPPED
            next_step.completed_at = datetime.now(UTC)
            await audit(
                workflow_id,
                "STEP_SKIPPED",
                {
                    "step_num": next_step.step_num,
                    "step_name": next_step.name,
                    "reason": "router evaluated",
                },
            )
            await emit(
                StepSkipped(
                    workflow_id=workflow_id,
                    step_num=next_step.step_num,
                    step_name=next_step.name,
                    agent_type=next_step.agent.name,
                    reason="router evaluated",
                )
            )
            workflow.current_step = next_step.step_num
            target = resolve_route(workflow, next_step, context)
            if target is None:
                workflow.state = WorkflowState.COMPLETED
                workflow.completed_at = datetime.now(UTC)
                return outcome
            try:
                reset_step_for_goto(target)
            except RuntimeError as exc:
                outcome.goto_reset_error = str(exc)
                return outcome
            next_step = target
            continue

        if evaluate_condition(next_step.condition, context):
            workflow.current_step = next_step.step_num
            if needs_approval(next_step):
                outcome.held_step = next_step
                return outcome
            next_step.status = StepStatus.RUNNING
            next_step.started_at = datetime.now(UTC)
            outcome.activated_step = next_step
            await emit(
                StepStarted(
                    workflow_id=workflow_id,
                    step_num=next_step.step_num,
                    step_name=next_step.name,
                    agent_type=next_step.agent.name,
                )
            )
            return outcome

        next_step.status = StepStatus.SKIPPED
        next_step.completed_at = datetime.now(UTC)
        reason = _skip_reason(next_step.condition, context)
        await audit(
            workflow_id,
            "STEP_SKIPPED",
            {
                "step_num": next_step.step_num,
                "step_name": next_step.name,
                "condition": next_step.condition,
                "reason": reason,
            },
        )
        await emit(
            StepSkipped(
                workflow_id=workflow_id,
                step_num=next_step.step_num,
                step_name=next_step.name,
                agent_type=next_step.agent.name,
                reason=reason,
            )
        )
        workflow.current_step = next_step.step_num
        next_step = workflow.get_next_step()

    workflow.state = WorkflowState.COMPLETED
    workflow.completed_at = datetime.now(UTC)
    return outcome
