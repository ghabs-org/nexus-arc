"""Tests for built-in workflow state engine adapter plugin."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nexus.plugins.builtin.workflow_state_engine_plugin import WorkflowStateEnginePlugin


class _FakeEngine:
    def __init__(self):
        self.pause_workflow = AsyncMock()
        self.resume_workflow = AsyncMock()
        self.approve_step = AsyncMock()
        self.deny_step = AsyncMock()
        self.get_workflow = AsyncMock()
        self.create_workflow = AsyncMock()
        self.start_workflow = AsyncMock()


@pytest.mark.asyncio
async def test_pause_workflow_resolves_issue_mapping():
    engine = _FakeEngine()
    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "issue_to_workflow_id": lambda issue: "wf-123" if issue == "123" else None,
        }
    )

    ok = await plugin.pause_workflow("123", reason="test")

    assert ok is True
    engine.pause_workflow.assert_awaited_once_with("wf-123")


@pytest.mark.asyncio
async def test_resume_workflow_returns_false_without_mapping():
    engine = _FakeEngine()
    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "issue_to_workflow_id": lambda _issue: None,
        }
    )

    ok = await plugin.resume_workflow("999")

    assert ok is False
    engine.resume_workflow.assert_not_called()


@pytest.mark.asyncio
async def test_get_workflow_status_formats_payload():
    engine = _FakeEngine()
    workflow = SimpleNamespace(
        id="wf-77",
        name="Demo Workflow",
        state=SimpleNamespace(value="running"),
        current_step=1,
        steps=[
            SimpleNamespace(name="triage", agent=SimpleNamespace(display_name="Triage")),
            SimpleNamespace(name="build", agent=SimpleNamespace(display_name="Builder")),
        ],
        created_at=None,
        updated_at=None,
        metadata={"k": "v"},
    )
    engine.get_workflow.return_value = workflow

    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "issue_workflow_map": {"77": "wf-77"},
        }
    )

    status = await plugin.get_workflow_status("77")

    assert status is not None
    assert status["workflow_id"] == "wf-77"
    assert status["current_step"] == 2
    assert status["total_steps"] == 2
    assert status["current_step_name"] == "build"
    assert status["current_agent"] == "Builder"


@pytest.mark.asyncio
async def test_approve_and_deny_step_delegate_to_engine():
    engine = _FakeEngine()
    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "issue_workflow_map": {"55": "wf-55"},
        }
    )

    approve_ok = await plugin.approve_step("55", approved_by="alice")
    deny_ok = await plugin.deny_step("55", denied_by="bob", reason="no")

    assert approve_ok is True
    assert deny_ok is True
    engine.approve_step.assert_awaited_once_with(
        "wf-55", approved_by="alice", step_num=None
    )
    engine.deny_step.assert_awaited_once_with(
        "wf-55", denied_by="bob", reason="no", step_num=None
    )


@pytest.mark.asyncio
async def test_create_workflow_for_issue_builds_workflow_and_maps_issue(tmp_path):
    engine = _FakeEngine()
    mapped = {"issue": None, "workflow_id": None}

    workflow_yaml = tmp_path / "workflow.yaml"
    workflow_yaml.write_text(
        "\n".join(
            [
                "name: Demo Flow",
                "full_workflow:",
                "  steps:",
                "    - name: triage",
                "      agent_type: triage",
            ]
        ),
        encoding="utf-8",
    )

    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "workflow_definition_path_resolver": lambda _project: str(workflow_yaml),
            "issue_to_workflow_map_setter": lambda issue, workflow_id: mapped.update(
                {"issue": issue, "workflow_id": workflow_id}
            ),
            "github_repo": "org/repo",
        }
    )

    workflow_id = await plugin.create_workflow_for_issue(
        issue_number="12",
        issue_title="demo-task",
        project_name="nexus",
        tier_name="full",
        task_type="feature",
        description="desc",
    )

    assert workflow_id == "nexus-12-full"
    engine.create_workflow.assert_awaited_once()
    created_workflow = engine.create_workflow.await_args.args[0]
    assert created_workflow.id == "nexus-12-full"
    assert created_workflow.metadata["github_issue_url"].endswith("/issues/12")
    assert mapped == {"issue": "12", "workflow_id": "nexus-12-full"}


@pytest.mark.asyncio
async def test_create_workflow_for_issue_returns_none_when_definition_missing(tmp_path):
    engine = _FakeEngine()
    missing = str(Path(tmp_path) / "missing.yaml")
    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "workflow_definition_path_resolver": lambda _project: missing,
        }
    )

    workflow_id = await plugin.create_workflow_for_issue(
        issue_number="12",
        issue_title="demo-task",
        project_name="nexus",
        tier_name="full",
        task_type="feature",
    )

    assert workflow_id is None
    engine.create_workflow.assert_not_called()


@pytest.mark.asyncio
async def test_start_workflow_delegates_to_engine():
    engine = _FakeEngine()
    plugin = WorkflowStateEnginePlugin({"engine_factory": lambda: engine})

    ok = await plugin.start_workflow("wf-99")

    assert ok is True
    engine.start_workflow.assert_awaited_once_with("wf-99")


@pytest.mark.asyncio
async def test_request_approval_gate_invokes_callbacks():
    from typing import Any

    captured: dict[str, Any] = {
        "set": {},
        "audit": (),
        "notify": {},
    }

    # The storage call takes these by position.
    def _set_pending_approval(issue_num, step_num, step_name, approvers, approval_timeout):
        captured["set"] = {"issue_num": issue_num, "step_num": step_num}

    def _audit_log(issue_num, event, details):
        captured["audit"] = (issue_num, event, details)

    def _notify_approval_required(**kwargs):
        captured["notify"] = kwargs

    plugin = WorkflowStateEnginePlugin(
        {
            "set_pending_approval": _set_pending_approval,
            "audit_log": _audit_log,
            "notify_approval_required": _notify_approval_required,
        }
    )

    ok = await plugin.request_approval_gate(
        workflow_id="wf-12",
        issue_number="12",
        step_num=4,
        step_name="review",
        agent_name="Reviewer",
        approvers=["lead"],
        approval_timeout=3600,
        project="nexus",
    )

    assert ok is True
    assert captured["set"]["issue_num"] == "12"
    assert captured["set"]["step_num"] == 4
    assert captured["audit"][0] == 12
    assert captured["audit"][1] == "APPROVAL_REQUESTED"
    assert captured["notify"]["issue_number"] == "12"


@pytest.mark.asyncio
async def test_approve_and_deny_invoke_clear_and_audit_callbacks():
    engine = _FakeEngine()
    callback_log = {"clear": [], "audit": []}

    def _clear_pending_approval(issue_num):
        callback_log["clear"].append(issue_num)

    def _audit_log(issue_num, event, details):
        callback_log["audit"].append((issue_num, event, details))

    plugin = WorkflowStateEnginePlugin(
        {
            "engine_factory": lambda: engine,
            "issue_workflow_map": {"9": "wf-9"},
            "clear_pending_approval": _clear_pending_approval,
            "audit_log": _audit_log,
        }
    )

    approve_ok = await plugin.approve_step("9", approved_by="alice")
    deny_ok = await plugin.deny_step("9", denied_by="bob", reason="no")

    assert approve_ok is True
    assert deny_ok is True
    assert callback_log["clear"] == ["9", "9"]
    assert callback_log["audit"][0][1] == "APPROVAL_GRANTED"
    assert callback_log["audit"][1][1] == "APPROVAL_DENIED"


# ---------------------------------------------------------------------------
# Storage backend selection tests
# ---------------------------------------------------------------------------


def test_build_storage_file_uses_storage_dir(tmp_path, monkeypatch):
    """file storage is selected by default when storage_dir is provided."""
    from nexus.adapters.storage.file import FileStorage

    monkeypatch.delenv("NEXUS_STORAGE_BACKEND", raising=False)
    plugin = WorkflowStateEnginePlugin({"storage_dir": str(tmp_path)})
    storage = plugin._build_storage()
    assert isinstance(storage, FileStorage)
    assert storage.base_path == tmp_path


def test_build_storage_file_explicit_storage_type(tmp_path):
    """Explicit storage_type='file' works the same as the default."""
    from nexus.adapters.storage.file import FileStorage

    plugin = WorkflowStateEnginePlugin({"storage_type": "file", "storage_dir": str(tmp_path)})
    storage = plugin._build_storage()
    assert isinstance(storage, FileStorage)


def test_build_storage_file_missing_dir_raises():
    """Missing storage_dir raises ValueError for file storage."""
    import pytest

    plugin = WorkflowStateEnginePlugin({"storage_type": "file"})
    with pytest.raises(ValueError, match="storage_dir"):
        plugin._build_storage()


def test_build_storage_file_env_var(tmp_path, monkeypatch):
    """NEXUS_STORAGE_DIR env var is used when storage_dir is absent."""
    from nexus.adapters.storage.file import FileStorage

    monkeypatch.setenv("NEXUS_STORAGE_DIR", str(tmp_path))
    monkeypatch.delenv("NEXUS_STORAGE_BACKEND", raising=False)
    plugin = WorkflowStateEnginePlugin({})
    storage = plugin._build_storage()
    assert isinstance(storage, FileStorage)


def test_build_storage_prebuilt_instance(tmp_path):
    """A pre-built StorageBackend instance in config is returned as-is."""
    from nexus.adapters.storage.file import FileStorage

    prebuilt = FileStorage(base_path=tmp_path)
    plugin = WorkflowStateEnginePlugin({"storage": prebuilt})
    assert plugin._build_storage() is prebuilt


def test_build_storage_postgres_requires_dsn_or_config():
    """Postgres storage raises ValueError when no connection_string/env is given."""
    import pytest

    # Ensure host environment does not satisfy Postgres config implicitly.
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.delenv("NEXUS_STORAGE_DSN", raising=False)

    plugin = WorkflowStateEnginePlugin({"storage_type": "postgres"})
    try:
        with pytest.raises(ValueError, match="connection_string"):
            plugin._build_storage()
    finally:
        monkeypatch.undo()


def test_build_storage_postgres_env_dsn(monkeypatch):
    """NEXUS_STORAGE_DSN env var is used when no storage_config is given."""
    from unittest.mock import patch

    from nexus.adapters.storage.postgres import PostgreSQLStorageBackend

    fake_dsn = "postgresql+psycopg2://user:pass@localhost/testdb"
    monkeypatch.setenv("NEXUS_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("NEXUS_STORAGE_DSN", fake_dsn)

    # Patch the constructor to avoid a real DB connection.
    with patch.object(
        PostgreSQLStorageBackend,
        "__init__",
        return_value=None,
    ) as mock_init:
        plugin = WorkflowStateEnginePlugin({})
        plugin._build_storage()
        mock_init.assert_called_once_with(connection_string=fake_dsn)


def test_build_storage_postgres_via_storage_config(monkeypatch):
    """storage_config dict with connection_string is forwarded to Postgres backend."""
    from unittest.mock import patch

    from nexus.adapters.storage.postgres import PostgreSQLStorageBackend

    fake_dsn = "postgresql+psycopg2://user:pass@host/db"
    monkeypatch.delenv("NEXUS_STORAGE_DSN", raising=False)

    with patch.object(
        PostgreSQLStorageBackend,
        "__init__",
        return_value=None,
    ) as mock_init:
        plugin = WorkflowStateEnginePlugin(
            {
                "storage_type": "postgres",
                "storage_config": {"connection_string": fake_dsn},
            }
        )
        plugin._build_storage()
        mock_init.assert_called_once_with(connection_string=fake_dsn)
