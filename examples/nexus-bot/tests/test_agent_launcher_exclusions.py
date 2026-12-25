"""Tests for issue-level tool exclusion persistence in agent launcher."""

import time
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _issue_from_allowed_account(monkeypatch):
    from nexus.core.runtime import agent_launcher

    monkeypatch.setattr(agent_launcher, "_load_issue_for_launch", lambda *_a, **_k: (None, ""))


def test_invoke_persists_claude_exclusion_when_rate_limited(monkeypatch):
    from nexus.core.runtime import agent_launcher

    class _FakeOrchestrator:
        def __init__(self):
            self._rate_limits = {"claude": {"until": time.time() + 300, "retries": 1}}

        def invoke_agent(self, **_kwargs):
            return 1234, SimpleNamespace(value="copilot")

    state = {}

    monkeypatch.setattr(agent_launcher, "_ensure_agent_definition", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(agent_launcher, "get_orchestrator", lambda _cfg: _FakeOrchestrator())
    monkeypatch.setattr(agent_launcher, "record_agent_launch", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_launcher.AuditStore, "audit_log", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        agent_launcher.HostStateManager, "load_launched_agents", lambda **_kwargs: dict(state)
    )
    monkeypatch.setattr(
        agent_launcher.HostStateManager, "save_launched_agents", lambda data: state.update(data)
    )

    pid, tool = agent_launcher.invoke_ai_agent(
        agents_dir="/tmp/agents",
        workspace_dir="/tmp/workspace",
        issue_url="https://github.com/acme/repo/issues/55",
        tier_name="full",
        task_content="task",
        continuation=True,
        agent_type="writer",
        project_name="nexus",
    )

    assert pid == 1234
    assert tool == "copilot"
    assert state["55"]["exclude_tools"] == ["claude"]


def test_tool_unavailable_persists_claude_exclusion(monkeypatch):
    from nexus.core.runtime import agent_launcher

    class _FakeOrchestrator:
        def __init__(self):
            self._rate_limits = {"claude": {"until": time.time() + 300, "retries": 1}}

        def invoke_agent(self, **_kwargs):
            raise agent_launcher.ToolUnavailableError(
                "All AI tools exhausted. Tried: ['claude(rate-limited)']"
            )

    state = {}

    monkeypatch.setattr(agent_launcher, "_ensure_agent_definition", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(agent_launcher, "get_orchestrator", lambda _cfg: _FakeOrchestrator())
    monkeypatch.setattr(agent_launcher.AuditStore, "audit_log", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        agent_launcher.HostStateManager, "load_launched_agents", lambda **_kwargs: dict(state)
    )
    monkeypatch.setattr(
        agent_launcher.HostStateManager, "save_launched_agents", lambda data: state.update(data)
    )

    pid, tool = agent_launcher.invoke_ai_agent(
        agents_dir="/tmp/agents",
        workspace_dir="/tmp/workspace",
        issue_url="https://github.com/acme/repo/issues/55",
        tier_name="full",
        task_content="task",
        continuation=True,
        agent_type="writer",
        project_name="nexus",
    )

    assert pid is None
    assert tool is None
    assert state["55"]["exclude_tools"] == ["claude"]


def test_invoke_logs_requester_user_id_on_agent_launch(monkeypatch):
    from nexus.core.runtime import agent_launcher

    class _FakeOrchestrator:
        def __init__(self):
            self._rate_limits = {}

        def invoke_agent(self, **_kwargs):
            return 7777, SimpleNamespace(value="claude")

    state = {}
    audit_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    monkeypatch.setattr(agent_launcher, "_ensure_agent_definition", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(agent_launcher, "get_orchestrator", lambda _cfg: _FakeOrchestrator())
    monkeypatch.setattr(agent_launcher, "record_agent_launch", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_launcher, "_attach_post_launch_watchdog", lambda **_kwargs: None)
    monkeypatch.setattr(
        agent_launcher.AuditStore,
        "audit_log",
        lambda *args, **kwargs: audit_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(
        agent_launcher.HostStateManager, "load_launched_agents", lambda **_kwargs: dict(state)
    )
    monkeypatch.setattr(
        agent_launcher.HostStateManager, "save_launched_agents", lambda data: state.update(data)
    )

    # Only the account bound to the issue counts, not the one the caller names.
    monkeypatch.setattr(
        agent_launcher, "_lookup_bound_issue_requester_nexus_id", lambda _url: "nexus-user-55"
    )
    monkeypatch.setattr(
        agent_launcher, "build_execution_env", lambda *_args, **_kwargs: ({}, None), raising=False
    )

    pid, tool = agent_launcher.invoke_ai_agent(
        agents_dir="/tmp/agents",
        workspace_dir="/tmp/workspace",
        issue_url="https://github.com/acme/repo/issues/55",
        tier_name="full",
        task_content="task",
        continuation=True,
        agent_type="writer",
        project_name="nexus",
        requester_nexus_id="nexus-user-55",
    )

    assert pid == 7777
    assert tool == "claude"

    launch_call = next(call for call in audit_calls if call[0][1] == "AGENT_LAUNCHED")
    assert launch_call[1]["user_id"] == "nexus-user-55"


def test_log_indicates_any_quota_failure_detects_session_summary():
    from nexus.core.runtime import agent_launcher

    text = (
        "402 You have no quota\n\n"
        "Total usage est: 0 Premium requests\n"
        "API time spent: 0s\n"
        "Total session time: 4s\n"
    )
    assert agent_launcher._log_indicates_any_quota_failure(text) is True


def test_log_indicates_any_quota_failure_false_without_summary():
    from nexus.core.runtime import agent_launcher

    text = "402 You have no quota"
    assert agent_launcher._log_indicates_any_quota_failure(text) is False
