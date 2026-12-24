from __future__ import annotations

import asyncio
import json
import shutil
from types import SimpleNamespace

import pytest

from nexus.connectors.run_as import RunAsContext, RunAsDenied, run_as_authority
from nexus.connectors.run_as_grants import GRANTS_DB_ENV, reset_default_grant_store
from nexus.core.agent_memory import AgentMemoryStore, MemoryLimitError
from nexus.core.cancel_registry import CancelRegistry
from nexus.core.models import AgentResult
from nexus.core.studio import StudioService
from nexus.core.studio_volumes import VolumeError, VolumeManager
from nexus.core.tool_guardrails import (
    ComputeBudget,
    ComputeBudgetExceeded,
    DiskGuard,
    DiskGuardError,
    run_with_budget,
)
from nexus.core.trace_context import trace_span


@pytest.fixture
def isolated_grants_db(tmp_path, monkeypatch):
    db_path = tmp_path / "grants.sqlite"
    monkeypatch.setenv(GRANTS_DB_ENV, str(db_path))
    reset_default_grant_store()
    old_grants = run_as_authority._grants
    run_as_authority._grants = None
    try:
        yield db_path
    finally:
        run_as_authority._grants = old_grants
        reset_default_grant_store()


def test_agent_memory_limits_overwrite_and_audit(tmp_path):
    store = AgentMemoryStore(
        tmp_path / "mem.sqlite",
        max_entries_per_agent=2,
        max_bytes_per_agent=20,
        max_entry_bytes=12,
    )
    with trace_span() as span:
        store.put("a1", "k1", "1234567890", actor="u1")
    assert store.get("a1", "k1")["value"] == "1234567890"
    assert store.usage("a1")["bytes"] == 10

    # Overwriting shrinks size and stays within entry/byte limits
    store.put("a1", "k1", "12345", actor="u1")
    assert store.usage("a1")["entries"] == 1
    assert store.usage("a1")["bytes"] == 5

    # Per-entry cap enforced
    with pytest.raises(MemoryLimitError):
        store.put("a1", "k2", "x" * 13)

    # Per-agent byte cap enforced (5 + 16 > 20 won't fit; 5 + 12 = 17 fits)
    store.put("a1", "k2", "y" * 12)
    with pytest.raises(MemoryLimitError):
        store.put("a1", "k3", "z")  # max_entries_per_agent=2

    store.delete("a1", "k1", actor="u2")
    assert store.get("a1", "k1") is None
    assert store.delete("a1", "k1") is False

    audit = store.audit_log("a1")
    assert [row["action"] for row in audit] == ["delete", "put", "put", "put"]
    assert audit[-1]["trace_id"] == span.trace_id
    assert audit[0]["actor"] == "u2"


def test_tool_guardrails_compute_budget_and_disk_guard(tmp_path, monkeypatch):
    async def _slow():
        await asyncio.sleep(1.0)

    budget = ComputeBudget(max_wall_seconds=0.05)
    with pytest.raises(ComputeBudgetExceeded):
        asyncio.run(run_with_budget(_slow(), budget))

    async def _fast():
        return 42

    assert asyncio.run(run_with_budget(_fast(), ComputeBudget(max_wall_seconds=5.0))) == 42

    guard = DiskGuard(tmp_path, min_free_bytes=1000, max_write_bytes=500)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=5000, used=3000, free=2000))
    assert guard.check_write(400)["free_bytes"] == 2000

    with pytest.raises(DiskGuardError):
        guard.check_write(501)

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=5000, used=4200, free=800))
    with pytest.raises(DiskGuardError):
        guard.check_write(10)


def test_cross_worker_cancel_registry_and_poll(tmp_path):
    class _Loop:
        def __init__(self):
            self.called = []

        def call_soon_threadsafe(self, fn):
            self.called.append(fn)
            fn()

    class _Task:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    studio = StudioService(tmp_path)
    loop, task = _Loop(), _Task()
    studio.active_tasks["run-abc"] = (loop, task)

    other_worker = CancelRegistry(studio.cancel_registry.path, worker_id="worker-b")
    other_worker.request_cancel("run-abc", requested_by="ops", reason="stop")
    assert studio.cancel_registry.is_cancelled("run-abc") is True

    cancelled = studio.poll_remote_cancellations()
    assert cancelled == ["run-abc"]
    assert task.cancelled is True

    # Already acknowledged; second poll is a no-op
    assert studio.poll_remote_cancellations() == []
    info = studio.cancel_registry.get("run-abc")
    assert info["origin_worker"] == "worker-b"
    assert info["acknowledged_by"] == studio.cancel_registry.worker_id


def test_volume_manager_crud_security_and_run_as(tmp_path, monkeypatch, isolated_grants_db):
    root = tmp_path / "vols"
    mgr = VolumeManager(root, max_file_bytes=1024)

    mgr.create_volume("work", description="Scratch")
    mgr.create_volume("ro", read_only=True)
    assert [v["name"] for v in mgr.list_volumes()] == ["ro", "work"]

    written = mgr.write_file("work", "notes/hello.txt", "ciao")
    assert written["size_bytes"] == 4
    assert mgr.read_file("work", "notes/hello.txt")["content"] == "ciao"

    mgr.write_file("work", "bin/data", "AQID", encoding="base64")
    assert mgr.read_file("work", "bin/data", encoding="base64")["content"] == "AQID"

    files = mgr.list_files("work", prefix="notes/")
    assert [f["path"] for f in files] == ["notes/hello.txt"]

    mgr.create_volume("copy")
    mgr.copy_file("work", "notes/hello.txt", "copy", "dup.txt")
    assert mgr.read_file("copy", "dup.txt")["content"] == "ciao"

    # Read-only enforcement
    with pytest.raises(VolumeError):
        mgr.write_file("ro", "x.txt", "no")
    with pytest.raises(VolumeError):
        mgr.delete_file("ro", "x.txt")

    # Path traversal and symlink escape rejected
    with pytest.raises(VolumeError):
        mgr.write_file("work", "../escape.txt", "bad")
    with pytest.raises(VolumeError):
        mgr.write_file("work", "/etc/passwd", "bad")

    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "work" / "link.txt"
    link.symlink_to(outside)
    with pytest.raises(VolumeError):
        mgr.read_file("work", "link.txt")

    # Run-as enforcement
    monkeypatch.setenv("NEXUS_RUN_AS_MODE", "enforce")
    with pytest.raises(RunAsDenied):
        mgr.read_file("work", "notes/hello.txt", run_as=RunAsContext.self_service("u1", ["github.*"]))
    assert (
        mgr.read_file(
            "work", "notes/hello.txt", run_as=RunAsContext.self_service("u1", ["volume.read"])
        )["content"]
        == "ciao"
    )

    assert mgr.delete_file("work", "notes/hello.txt") is True
    assert mgr.delete_volume("copy") is True


def test_evaluate_records_run_as_trace_id_and_cost_rollup(tmp_path, monkeypatch, isolated_grants_db):
    class _Provider:
        async def check_availability(self):
            return True

        async def execute_agent(self, context):
            return AgentResult(success=True, output="hello world")

    studio = StudioService(tmp_path, provider_factory=lambda _name: _Provider())
    agent = studio.save_definition(
        "agents", {"name": "Eval Agent", "instructions": "Reply", "provider": "codex"}
    )
    suite = studio.catalog.save(
        "evaluations",
        {
            "name": "Smoke Suite",
            "data": {
                "target_kind": "agent",
                "target_id": agent["id"],
                "cases": [{"input": "say hi", "contains": ["hello"], "excludes": []}],
            },
        },
    )
    monkeypatch.setattr(
        studio.telemetry,
        "summarize_run_tokens",
        lambda _run_id: {
            "total": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20, "cost_usd": 0.0042}
        },
    )

    studio._write(
        studio._path("runs", "eval-run-1"),
        {"id": "eval-run-1", "kind": "evaluation", "status": "running", "output": ""},
    )
    payload = {
        "kind": "evaluation",
        "evaluation_id": suite["id"],
        "requester_nexus_id": "owner-1",
        "suite_snapshot": suite,
        "variants": [{"name": "default", "provider": "codex"}],
        "_experiment_settings": {"repeats": 1, "threshold": 1, "enforce": False},
    }
    raw = asyncio.run(studio.operations.evaluate("eval-run-1", payload))
    report = json.loads(raw)

    assert report["trace_id"]
    assert report["run_as"] == {"principal_id": "owner-1", "acting_for": "owner-1"}
    assert report["cost_usd"] == 0.0042
    assert report["usage"]["total_tokens"] == 20
    assert report["results"][0]["trace_id"]
    assert report["results"][0]["span_id"]
    assert report["results"][0]["passed"] is True


def test_studio_tool_run_enforces_compute_budget(tmp_path):
    from nexus.core.tool_guardrails import ExecutionGuard
    from nexus.tools import ToolResult, tool_registry

    tool_name = "_test_slow_budget_tool"

    async def _slow_tool():
        await asyncio.sleep(1.0)
        return ToolResult(ok=True, output="late")

    tool_registry.register(tool_name, _slow_tool)
    try:
        studio = StudioService(tmp_path)
        studio.guardrails = ExecutionGuard(tmp_path, max_wall_seconds=0.05)
        run = studio.start_run({"kind": "tool", "tool": tool_name})
        with pytest.raises(ComputeBudgetExceeded):
            asyncio.run(
                studio._execute_async(
                    run["id"],
                    {"kind": "tool", "tool": tool_name, "args": [], "kwargs": {}},
                    run.get("session_id") or "s-budget",
                )
            )
    finally:
        tool_registry.unregister(tool_name, func=_slow_tool)
