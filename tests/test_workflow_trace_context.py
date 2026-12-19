from __future__ import annotations

from typing import Any

import pytest

from nexus.adapters.storage.base import StorageBackend
from nexus.core.models import (
    Agent,
    AuditEvent,
    Workflow,
    WorkflowState,
    WorkflowStep,
)
from nexus.core.trace_context import current_span, trace_span
from nexus.core.workflow import WorkflowEngine

INCOMING_TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
INCOMING_TRACEPARENT = f"00-{INCOMING_TRACE_ID}-00f067aa0ba902b7-01"


class _InMemoryStorage(StorageBackend):
    def __init__(self) -> None:
        self._workflows: dict[str, Workflow] = {}
        self._audit: list[AuditEvent] = []

    async def save_workflow(self, workflow: Workflow) -> None:
        self._workflows[workflow.id] = workflow

    async def load_workflow(self, workflow_id: str) -> Workflow | None:
        return self._workflows.get(workflow_id)

    async def list_workflows(self, state=None, limit: int = 100):
        return list(self._workflows.values())

    async def delete_workflow(self, workflow_id: str) -> bool:
        return bool(self._workflows.pop(workflow_id, None))

    async def append_audit_event(self, event: AuditEvent) -> None:
        self._audit.append(event)

    async def get_audit_log(self, workflow_id: str, since=None) -> list[AuditEvent]:
        return [e for e in self._audit if e.workflow_id == workflow_id]

    async def save_agent_metadata(self, wid: str, name: str, meta: dict[str, Any]) -> None:
        pass

    async def get_agent_metadata(self, wid: str, name: str) -> dict[str, Any] | None:
        return None

    async def cleanup_old_workflows(self, older_than_days: int = 30) -> int:
        return 0


def _make_workflow(wf_id: str = "wf-trace") -> Workflow:
    steps = [
        WorkflowStep(
            step_num=1,
            name="plan",
            agent=Agent(name="planner", display_name="Planner", description="p", timeout=60, max_retries=1),
            prompt_template="plan",
        ),
        WorkflowStep(
            step_num=2,
            name="build",
            agent=Agent(name="builder", display_name="Builder", description="b", timeout=60, max_retries=1),
            prompt_template="build",
            final_step=True,
        ),
    ]
    return Workflow(id=wf_id, name="Trace WF", version="1.0", steps=steps, state=WorkflowState.PENDING)


@pytest.mark.asyncio
async def test_create_workflow_populates_trace_metadata():
    storage = _InMemoryStorage()
    engine = WorkflowEngine(storage)
    wf = await engine.create_workflow(_make_workflow())

    assert wf.metadata["trace_id"]
    assert wf.metadata["traceparent"].startswith(f"00-{wf.metadata['trace_id']}-")
    log = await engine.get_audit_log(wf.id)
    assert log[0].data["trace_id"] == wf.metadata["trace_id"]
    assert log[0].data["span_id"]


@pytest.mark.asyncio
async def test_create_workflow_continues_incoming_trace():
    storage = _InMemoryStorage()
    engine = WorkflowEngine(storage)

    with trace_span(traceparent=INCOMING_TRACEPARENT):
        wf = await engine.create_workflow(_make_workflow())

    assert wf.metadata["trace_id"] == INCOMING_TRACE_ID
    assert wf.metadata["traceparent"].startswith(f"00-{INCOMING_TRACE_ID}-")


@pytest.mark.asyncio
async def test_start_and_complete_steps_share_trace_with_distinct_spans():
    storage = _InMemoryStorage()
    seen_transition_traces: list[tuple[str, str]] = []
    seen_complete_traces: list[tuple[str, str]] = []

    async def on_transition(_wf, _to_step, _outputs):
        span = current_span()
        assert span is not None
        seen_transition_traces.append((span.trace_id, span.span_id))

    async def on_complete(_wf, _outputs):
        span = current_span()
        assert span is not None
        seen_complete_traces.append((span.trace_id, span.span_id))

    engine = WorkflowEngine(
        storage,
        on_step_transition=on_transition,
        on_workflow_complete=on_complete,
    )
    wf = await engine.create_workflow(_make_workflow())
    trace_id = wf.metadata["trace_id"]

    await engine.start_workflow(wf.id)
    await engine.complete_step(wf.id, 1, {"plan": "ok"})
    await engine.complete_step(wf.id, 2, {"build": "done"})

    assert len(seen_transition_traces) == 1
    assert seen_transition_traces[0][0] == trace_id
    assert len(seen_complete_traces) == 1
    assert seen_complete_traces[0][0] == trace_id

    log = await engine.get_audit_log(wf.id)
    event_types = {e.event_type for e in log}
    assert {"WORKFLOW_CREATED", "WORKFLOW_STARTED"}.issubset(event_types)
    assert all(e.data["trace_id"] == trace_id for e in log)

    # Distinct lifecycle calls should have distinct span_ids
    created_span = next(e.data["span_id"] for e in log if e.event_type == "WORKFLOW_CREATED")
    started_span = next(e.data["span_id"] for e in log if e.event_type == "WORKFLOW_STARTED")
    assert created_span != started_span
    assert seen_transition_traces[0][1] not in {created_span, started_span}
    assert seen_complete_traces[0][1] not in {created_span, started_span, seen_transition_traces[0][1]}
