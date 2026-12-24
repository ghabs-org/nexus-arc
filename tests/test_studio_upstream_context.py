"""Regression tests for upstream context propagation in Studio Graph v1, v2 and Quick Build."""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from nexus.core.models import AgentResult
from nexus.core.studio import StudioService


def wait_run(studio, run, status="completed"):
    until = time.monotonic() + 8
    while time.monotonic() < until:
        current = studio.run(run["id"])
        if current["status"] not in {"running", "queued"}:
            assert current["status"] == status, current
            return current
        time.sleep(0.01)
    pytest.fail("Workflow run did not reach expected state")


def make_studio(tmp_path, outputs=None, decision_client=None, builder_factory=None):
    calls = []
    outputs = dict(outputs or {})

    class Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            calls.append(context)
            for marker, response in outputs.items():
                if marker in context.prompt:
                    return AgentResult(success=True, output=response)
            return AgentResult(success=True, output=f"response-{len(calls)}")

    workbench_options = {"decision_client": decision_client} if decision_client else None
    studio = StudioService(
        tmp_path,
        provider_factory=lambda _name: Provider(),
        builder_factory=builder_factory,
        workbench_options=workbench_options,
    )
    studio.save_definition("agents", {"name": "Worker", "instructions": "Do step"})
    return studio, calls


def _typed_decision_config():
    return {
        "format": "nexus-typed-decision/v1",
        "backend": "openrouter",
        "model": "typesafe/jev-1.13",
        "questions": {
            "route": {
                "type": "choice",
                "instructions": "Choose route",
                "criteria": {"proceed": "Continue", "stop": "Stop"},
            }
        },
        "route_on": "route",
        "routes": {"proceed": "b"},
        "default": "b",
        "escalate": "b",
        "escalation_mode": "handoff",
        "min_confidence": 0.5,
    }


def _typed_decision_answers():
    return {
        "route": {
            "type": "choice",
            "choice": "proceed",
            "confidence": 0.95,
            "probabilities": {"proceed": 0.95, "stop": 0.05},
        }
    }


def _legacy_decision_config():
    return {
        "instructions": "Choose route",
        "options": {"proceed": "Continue", "stop": "Stop"},
        "default": "proceed",
        "backend": "openrouter",
        "threshold": 0.5,
    }


def test_graph_v2_propagates_upstream_outputs_by_default(tmp_path):
    studio, calls = make_studio(tmp_path, outputs={"STEP_A": "alpha-result"})
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Chain v2",
                "graph": {
                    "version": 2,
                    "nodes": [
                        {"id": "a", "name": "A", "kind": "agent", "agent_id": "worker", "prompt": "STEP_A {task}"},
                        {"id": "b", "name": "B", "kind": "agent", "agent_id": "worker", "prompt": "STEP_B {task}"},
                    ],
                    "edges": [
                        {"source": "START", "target": "a"},
                        {"source": "a", "target": "b"},
                    ],
                },
            },
        )
        wait_run(studio, studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "root-task"}))
        assert len(calls) == 2
        prompt_b = calls[1].prompt
        assert "STEP_B root-task" in prompt_b
        assert "Completed upstream nodes:" in prompt_b
        assert "alpha-result" in prompt_b
    finally:
        studio.close()


def test_graph_v2_passthrough_across_delay_and_approval(tmp_path):
    studio, calls = make_studio(tmp_path, outputs={"STEP_A": "alpha-payload"})
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Control passthrough v2",
                "graph": {
                    "version": 2,
                    "nodes": [
                        {"id": "a", "name": "A", "kind": "agent", "agent_id": "worker", "prompt": "STEP_A {task}"},
                        {"id": "wait", "name": "Wait", "kind": "delay", "delay_seconds": 0},
                        {"id": "gate", "name": "Gate", "kind": "approval"},
                        {"id": "b", "name": "B", "kind": "agent", "agent_id": "worker", "prompt": "STEP_B {task}"},
                    ],
                    "edges": [
                        {"source": "START", "target": "a"},
                        {"source": "a", "target": "wait"},
                        {"source": "wait", "target": "gate"},
                        {"source": "gate", "target": "b"},
                    ],
                },
            },
        )
        paused = wait_run(
            studio,
            studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "root-task"}),
            "waiting",
        )
        wait_run(studio, studio.graph.resume(paused["id"], "approve"))
        assert len(calls) == 2
        prompt_b = calls[1].prompt
        assert "Completed upstream nodes:" in prompt_b
        assert "alpha-payload" in prompt_b
        assert "Waited" not in prompt_b
        assert '"approved": true' not in prompt_b
    finally:
        studio.close()


@pytest.mark.parametrize("typed", [False, True])
def test_graph_v2_decision_receives_json_upstream_and_forwards_both(tmp_path, typed):
    decision_states = []

    def decide(state, questions, **kwargs):
        decision_states.append(state)
        if typed:
            return _typed_decision_answers()
        return {"route": {"choice": "proceed", "confidence": 0.95}}

    json_output = json.dumps({"score": 42, "summary": "ok-from-a"})
    studio, calls = make_studio(tmp_path, outputs={"STEP_A": json_output}, decision_client=decide)
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Decision passthrough v2",
                "graph": {
                    "version": 2,
                    "nodes": [
                        {"id": "a", "name": "A", "kind": "agent", "agent_id": "worker", "prompt": "STEP_A {task}"},
                        {
                            "id": "decide",
                            "name": "Decide",
                            "kind": "decision",
                            "decision": _typed_decision_config() if typed else _legacy_decision_config(),
                        },
                        {"id": "b", "name": "B", "kind": "agent", "agent_id": "worker", "prompt": "STEP_B {task}"},
                    ],
                    "edges": [
                        {"source": "START", "target": "a"},
                        {"source": "a", "target": "decide"},
                        {"source": "decide", "target": "b", "choice": "b" if typed else "proceed"},
                    ],
                },
            },
        )
        wait_run(studio, studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "root-task"}))
        assert len(decision_states) == 1
        assert "Previous results:" in decision_states[0]
        assert "ok-from-a" in decision_states[0]
        assert len(calls) == 2
        prompt_b = calls[1].prompt
        assert "Completed upstream nodes:" in prompt_b
        assert "ok-from-a" in prompt_b
        assert "proceed" in prompt_b
    finally:
        studio.close()


@pytest.mark.parametrize("explicit_input", [{"ref": "input"}, {"ref": "nodes.a"}])
def test_graph_v2_explicit_input_opts_out_of_auto_upstream_append(tmp_path, explicit_input):
    studio, calls = make_studio(tmp_path, outputs={"STEP_A": "alpha-result"})
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Explicit input v2",
                "graph": {
                    "version": 2,
                    "nodes": [
                        {"id": "a", "name": "A", "kind": "agent", "agent_id": "worker", "prompt": "STEP_A {task}"},
                        {
                            "id": "b",
                            "name": "B",
                            "kind": "agent",
                            "agent_id": "worker",
                            "prompt": "STEP_B {task}",
                            "input": explicit_input,
                        },
                    ],
                    "edges": [
                        {"source": "START", "target": "a"},
                        {"source": "a", "target": "b"},
                    ],
                },
            },
        )
        wait_run(studio, studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "root-task"}))
        assert len(calls) == 2
        prompt_b = calls[1].prompt
        assert "Completed upstream nodes:" not in prompt_b
        if explicit_input == {"ref": "input"}:
            assert "STEP_B root-task" in prompt_b
            assert "alpha-result" not in prompt_b
        else:
            assert "STEP_B alpha-result" in prompt_b
    finally:
        studio.close()


def test_graph_v2_interop_template_does_not_auto_append(tmp_path):
    studio, calls = make_studio(tmp_path, outputs={"STEP_A": "alpha-result"})
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Interop isolated v2",
                "graph": {
                    "version": 2,
                    "mapping_language": "interop-template/v1",
                    "nodes": [
                        {"id": "a", "name": "A", "kind": "agent", "agent_id": "worker", "prompt": "STEP_A {task}"},
                        {"id": "b", "name": "B", "kind": "agent", "agent_id": "worker", "prompt": "STEP_B {task}"},
                    ],
                    "edges": [
                        {"source": "START", "target": "a"},
                        {"source": "a", "target": "b"},
                    ],
                },
            },
        )
        wait_run(studio, studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "root-task"}))
        assert len(calls) == 2
        assert "Completed upstream nodes:" not in calls[1].prompt
        assert "STEP_B root-task" in calls[1].prompt
    finally:
        studio.close()


def test_graph_v1_passthrough_delay_decision_and_approval(tmp_path):
    decision_states = []

    def decide(state, questions, **kwargs):
        decision_states.append(state)
        return {"route": {"choice": "proceed", "confidence": 0.95}}

    studio, calls = make_studio(tmp_path, outputs={"STEP_A": "alpha-v1"}, decision_client=decide)
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Passthrough v1",
                "graph": {
                    "nodes": [
                        {"id": "a", "name": "A", "agent_id": "worker", "prompt": "STEP_A {task}"},
                        {"id": "wait", "name": "Wait", "kind": "delay", "delay_seconds": 0},
                        {"id": "gate", "name": "Gate", "kind": "approval"},
                        {"id": "decide", "name": "Decide", "kind": "decision", "decision": _legacy_decision_config()},
                        {"id": "b", "name": "B", "agent_id": "worker", "prompt": "STEP_B {task}"},
                    ],
                    "edges": [
                        {"source": "START", "target": "a"},
                        {"source": "a", "target": "wait"},
                        {"source": "wait", "target": "gate"},
                        {"source": "gate", "target": "decide"},
                        {"source": "decide", "target": "b", "choice": "proceed"},
                    ],
                },
            },
        )
        paused = wait_run(
            studio,
            studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "root-task"}),
            "waiting",
        )
        wait_run(studio, studio.graph.resume(paused["id"], "approve"))
        assert len(decision_states) == 1
        assert "Previous results:" in decision_states[0]
        assert "alpha-v1" in decision_states[0]
        assert "Waited" not in decision_states[0]
        assert len(calls) == 2
        prompt_b = calls[1].prompt
        assert "Completed upstream nodes:" in prompt_b
        assert "alpha-v1" in prompt_b
        assert "proceed" in prompt_b
        assert "Waited" not in prompt_b
        assert "Approved by local operator" not in prompt_b
    finally:
        studio.close()


def test_graph_v1_start_approval_integration_keeps_approval_output(tmp_path):
    studio, _ = make_studio(tmp_path)
    adapter = AsyncMock()
    adapter.add_comment.return_value = {"id": "c-1"}
    studio.connections.factories["github"] = lambda *args: adapter
    studio.catalog.save(
        "connectors",
        {
            "name": "Git",
            "data": {"type": "github", "repo": "o/r", "actions": ["comment"], "enabled": True},
        },
    )
    try:
        wf = studio.save_definition(
            "workflows",
            {
                "name": "Start gate",
                "graph": {
                    "nodes": [
                        {"id": "gate", "name": "Approve", "kind": "approval"},
                        {
                            "id": "send",
                            "name": "Comment",
                            "kind": "integration",
                            "connector_id": "git",
                            "action": "comment",
                            "arguments": {"issue_id": "1", "body": "{previous}"},
                        },
                    ],
                    "edges": [
                        {"source": "START", "target": "gate"},
                        {"source": "gate", "target": "send"},
                    ],
                },
            },
        )
        paused = wait_run(
            studio,
            studio.start_run({"kind": "workflow", "workflow_id": wf["id"], "task": "Evidence"}),
            "waiting",
        )
        wait_run(studio, studio.graph.resume(paused["id"], "approve"))
        assert adapter.add_comment.await_count == 1
        assert "Approved by local operator" in str(adapter.add_comment.await_args)
    finally:
        studio.close()


def test_quick_build_prompt_documents_v2_data_references(tmp_path):
    captured = []
    proposal = {
        "name": "Echo build",
        "summary": "Minimal build",
        "assumptions": [],
        "agents": [
            {
                "id": "helper",
                "name": "Helper",
                "description": "Helps",
                "instructions": "Help",
                "provider": "codex",
                "model": "",
            }
        ],
        "workflow": {
            "id": "flow",
            "name": "Flow",
            "description": "Sequential",
            "steps": [{"id": "s1", "name": "Step 1", "agent_type": "helper", "prompt": "{task}"}],
        },
    }

    class BuilderProvider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            captured.append(context.prompt)
            return AgentResult(success=True, output=json.dumps(proposal))

    studio, _ = make_studio(tmp_path, builder_factory=lambda _name: BuilderProvider())
    try:
        queued = studio.start_run({"kind": "build", "build_id": "prompt-check-1", "task": "Build a helper"})
        wait_run(studio, queued)
        assert captured
        prompt = captured[0]
        assert '{"ref":"nodes.<upstream_node_id>"}' in prompt
        assert "version:2 graphs" in prompt
        assert "when input is omitted" in prompt
    finally:
        studio.close()
