"""Unified Graph v1 + v2 execution through StudioWorkflowV2."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from nexus.core.models import AgentResult
from nexus.core.studio import StudioService
from nexus.tools import tool_registry


def _wait(service, run, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = service.run(run["id"])
        if current["status"] not in {"queued", "running"}:
            return current
        time.sleep(0.01)
    pytest.fail(f"Run {run['id']} did not finish in time")


def _make_service(tmp_path, calls=None):
    seen = calls if calls is not None else []

    class Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            seen.append(context.prompt)
            return AgentResult(success=True, output=f"out:{context.prompt.splitlines()[-1]}")

    service = StudioService(tmp_path, provider_factory=lambda _n: Provider())
    service.save_definition("agents", {"name": "Worker", "instructions": "Work"})
    return service, seen


def test_graph_v1_delegates_directly_to_structured_engine(tmp_path, monkeypatch):
    service, calls = _make_service(tmp_path)
    try:
        graph = {
            "nodes": [{"id": "step_a", "name": "Step A", "agent_id": "worker", "prompt": "{task}"}],
            "edges": [{"source": "START", "target": "step_a"}],
        }
        service.save_definition("workflows", {"name": "V1 Single", "graph": graph})
        delegated = []
        original_execute = service.graph.structured.execute

        async def spy(run_id, payload, document=None):
            delegated.append((run_id, bool(document)))
            return await original_execute(run_id, payload, document)

        monkeypatch.setattr(service.graph.structured, "execute", spy)
        run = _wait(
            service,
            service.start_run({"kind": "workflow", "workflow_id": "v1-single", "task": "hello"}),
        )
        assert run["status"] == "completed", run
        assert delegated == [(run["id"], True)]
        assert "out:hello" in run["output"]
        assert len(calls) == 1
    finally:
        service.close()


def test_graph_v1_approval_approve_and_reject_through_unified_resume(tmp_path):
    service, _calls = _make_service(tmp_path)
    try:
        adapter = AsyncMock()
        adapter.add_comment.return_value = {"ok": True}
        service.connections.factories["github"] = lambda *args: adapter
        service.catalog.save(
            "connectors",
            {
                "name": "Git",
                "data": {
                    "type": "github",
                    "repo": "o/r",
                    "actions": ["comment"],
                    "enabled": True,
                },
            },
        )
        graph = {
            "nodes": [
                {"id": "draft", "name": "Draft", "agent_id": "worker", "prompt": "{task}"},
                {"id": "gate", "name": "Approve", "kind": "approval"},
                {
                    "id": "post",
                    "name": "Post",
                    "kind": "integration",
                    "connector_id": "git",
                    "action": "comment",
                    "arguments": {"issue_id": "1", "body": "{previous}"},
                },
            ],
            "edges": [
                {"source": "START", "target": "draft"},
                {"source": "draft", "target": "gate"},
                {"source": "gate", "target": "post"},
            ],
        }
        service.save_definition("workflows", {"name": "V1 Gate", "graph": graph})

        paused = _wait(
            service,
            service.start_run({"kind": "workflow", "workflow_id": "v1-gate", "task": "ship it"}),
        )
        assert paused["status"] == "waiting"
        approved = _wait(service, service.graph.resume(paused["id"], "approve"))
        assert approved["status"] == "completed", approved
        gate_state = service._read(service._path("graph-runs", paused["id"]))
        assert gate_state["outputs"]["gate"].startswith("Approved by local operator")
        assert "out:ship it" in str(adapter.add_comment.await_args)

        paused2 = _wait(
            service,
            service.start_run({"kind": "workflow", "workflow_id": "v1-gate", "task": "skip it"}),
        )
        assert paused2["status"] == "waiting"
        rejected = service.graph.resume(paused2["id"], "reject")
        assert rejected["status"] == "cancelled"
        assert rejected["error"] == "Rejected by local operator"
    finally:
        service.close()


def test_graph_v1_tool_rendering_and_retry_traces(tmp_path, monkeypatch):
    service, _calls = _make_service(tmp_path)
    try:
        attempts = {"count": 0}
        tool_name = f"test:unified_flaky_{id(service)}"

        async def flaky_tool(text=""):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("transient tool error")
            return f"echo:{text}"

        tool_registry.register(tool_name, flaky_tool, category="test", description="flaky")
        try:
            graph = {
                "nodes": [
                    {"id": "prep", "name": "Prep", "agent_id": "worker", "prompt": "{task}"},
                    {
                        "id": "call",
                        "name": "Call",
                        "kind": "tool",
                        "tool_id": tool_name,
                        "args": ["{task}|{previous}"],
                        "retries": 1,
                    },
                ],
                "edges": [
                    {"source": "START", "target": "prep"},
                    {"source": "prep", "target": "call"},
                ],
            }
            service.save_definition("workflows", {"name": "V1 Tool Retry", "graph": graph})
            run = _wait(
                service,
                service.start_run(
                    {"kind": "workflow", "workflow_id": "v1-tool-retry", "task": "ping"}
                ),
            )
            assert run["status"] == "completed", run
            assert run["provider"] == "local-tool"
            assert "echo:ping|out:ping" in run["output"]
            call_traces = [
                t for t in service.records("node-traces") if t["node_id"] == "call"
            ]
            assert {t["status"] for t in call_traces} == {"failed", "completed"}
            assert attempts["count"] == 2
        finally:
            tool_registry._tools.pop(tool_name, None)
    finally:
        service.close()


def test_graph_v2_falls_back_to_expanded_task_and_prefers_workflow_input(tmp_path):
    service, _calls = _make_service(tmp_path)
    try:
        graph = {
            "version": 2,
            "nodes": [{"id": "echo", "name": "Echo", "kind": "agent", "agent_id": "worker"}],
            "edges": [{"source": "START", "target": "echo"}],
        }
        service.save_definition("workflows", {"name": "V2 Input", "graph": graph})
        document = service.definition("workflows", "v2-input")

        run_id_1 = "v2-expanded-only"
        service._write(
            service._path("runs", run_id_1),
            {"id": run_id_1, "kind": "workflow", "status": "running", "task": "raw"},
        )
        out_1 = asyncio.run(
            service.graph.execute(
                run_id_1,
                {
                    "kind": "workflow",
                    "workflow_id": "v2-input",
                    "task": "raw",
                    "expanded_task": "expanded-text",
                },
                document,
            )
        )
        assert "out:expanded-text" in out_1

        run_id_2 = "v2-explicit-input"
        service._write(
            service._path("runs", run_id_2),
            {"id": run_id_2, "kind": "workflow", "status": "running", "task": "raw"},
        )
        out_2 = asyncio.run(
            service.graph.execute(
                run_id_2,
                {
                    "kind": "workflow",
                    "workflow_id": "v2-input",
                    "task": "raw",
                    "expanded_task": "expanded-text",
                    "workflow_input": "explicit-input",
                },
                document,
            )
        )
        assert "out:explicit-input" in out_2
    finally:
        service.close()


def test_steps_workflow_to_graph_v2_converts_validates_and_propagates_context(tmp_path):
    from nexus.core.studio_workflow_v2 import steps_workflow_to_graph_v2

    service, calls = _make_service(tmp_path)
    try:
        legacy_doc = {
            "apiVersion": "nexus-arc/v1",
            "kind": "Workflow",
            "metadata": {"name": "Migrated", "description": "Two-step pipeline"},
            "steps": [
                {
                    "id": "step_one",
                    "name": "Step One",
                    "agent_type": "worker",
                    "prompt_template": "Collect: {task}",
                },
                {
                    "id": "step_two",
                    "name": "Step Two",
                    "agent_type": "worker",
                    "prompt_template": "Analyze: {task}",
                },
            ],
        }
        converted = steps_workflow_to_graph_v2(legacy_doc)
        assert converted["graph"]["version"] == 2
        assert "steps" not in converted
        service.save_definition(
            "workflows",
            {"name": converted["metadata"]["name"], "graph": converted["graph"]},
        )
        run = _wait(
            service,
            service.start_run({"kind": "workflow", "workflow_id": "migrated", "task": "alpha"}),
        )
        assert run["status"] == "completed", run
        assert len(calls) == 2
        assert "Completed upstream nodes:" in calls[1]
        assert "out:Collect: alpha" in calls[1]
    finally:
        service.close()


def test_steps_workflow_to_graph_v2_rejects_unsupported_legacy_fields():
    from nexus.core.studio_workflow_v2 import steps_workflow_to_graph_v2

    for bad_field in ("routes", "parallel", "approval_gate"):
        doc = {
            "metadata": {"name": "Bad"},
            "steps": [{"id": "s1", "agent_type": "worker", bad_field: True}],
        }
        with pytest.raises(ValueError, match="Unsupported legacy step fields"):
            steps_workflow_to_graph_v2(doc)

    with pytest.raises(ValueError, match="without an existing graph"):
        steps_workflow_to_graph_v2({"graph": {"version": 2, "nodes": [], "edges": []}})
