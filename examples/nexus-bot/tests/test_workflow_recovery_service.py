from unittest.mock import MagicMock

from nexus.core.workflow_runtime.workflow_recovery_service import (
    recover_orphaned_running_agents,
    run_stuck_agents_cycle,
)


def test_run_stuck_agents_cycle_success_logs_and_clears():
    logger = MagicMock()
    calls = {"orchestrator": 0, "orphans": 0, "signals": 0, "clear": 0, "record": 0}

    run_stuck_agents_cycle(
        logger=logger,
        base_dir="/tmp/base",
        scope="stuck-agents:loop",
        orchestrator_check_stuck_agents=lambda _base: calls.__setitem__(
            "orchestrator", calls["orchestrator"] + 1
        ),
        recover_orphaned_running_agents=lambda: calls.__setitem__("orphans", calls["orphans"] + 1)
        or 2,
        recover_unmapped_issues_from_completions=lambda: calls.__setitem__(
            "signals", calls["signals"] + 1
        )
        or 1,
        clear_polling_failures=lambda _scope: calls.__setitem__("clear", calls["clear"] + 1),
        record_polling_failure=lambda _scope, _exc: calls.__setitem__(
            "record", calls["record"] + 1
        ),
    )

    assert calls == {"orchestrator": 1, "orphans": 1, "signals": 1, "clear": 1, "record": 0}
    assert logger.info.call_count >= 2


def test_run_stuck_agents_cycle_records_failure():
    logger = MagicMock()
    recorded = []

    def _boom(_base):
        raise RuntimeError("boom")

    run_stuck_agents_cycle(
        logger=logger,
        base_dir="/tmp/base",
        scope="stuck-agents:loop",
        orchestrator_check_stuck_agents=_boom,
        recover_orphaned_running_agents=lambda: 0,
        recover_unmapped_issues_from_completions=lambda: 0,
        clear_polling_failures=lambda _scope: None,
        record_polling_failure=lambda scope, exc: recorded.append((scope, str(exc))),
    )

    assert recorded == [("stuck-agents:loop", "boom")]
    logger.error.assert_called_once()


def test_recover_orphaned_running_agents_passes_repo_override():
    logger = MagicMock()
    runtime = MagicMock()
    runtime.get_workflow_state.return_value = None
    runtime.get_expected_running_agent.return_value = "developer"
    runtime.is_process_running.return_value = False
    runtime.is_pid_alive.return_value = False
    runtime.is_issue_open.return_value = True
    runtime.should_retry_dead_agent.return_value = True
    runtime.launch_agent.return_value = (4321, "codex")

    recovered = recover_orphaned_running_agents(
        max_relaunches=3,
        logger=logger,
        orchestrator=MagicMock(),
        runtime=runtime,
        load_all_mappings=lambda: {"88": "nexus-88-full"},
        load_launched_agents=lambda **_kwargs: {},
        orphan_recovery_last_attempt={},
        orphan_recovery_cooldown_seconds=0,
        resolve_project_for_issue=lambda issue_num, workflow_id=None: "nexus",
        resolve_repo_for_issue=lambda issue_num, default_project=None: "ghabs-org/nexus-arc",
        reconcile_closed_or_missing_issue=None,
    )

    assert recovered == 1
    runtime.launch_agent.assert_called_once_with(
        "88",
        "developer",
        trigger_source="orphan-recovery",
        repo_override="ghabs-org/nexus-arc",
    )


def test_recover_orphaned_running_agents_falls_back_when_runtime_does_not_accept_repo_override():
    logger = MagicMock()

    class LegacyRuntime:
        def __init__(self):
            self.calls = []

        def get_workflow_state(self, _issue_num):
            return None

        def get_expected_running_agent(self, _issue_num):
            return "developer"

        def is_process_running(self, _issue_num):
            return False

        def is_pid_alive(self, _pid):
            return False

        def is_issue_open(self, _issue_num, _repo_name):
            return True

        def should_retry_dead_agent(self, _issue_num, _expected_agent):
            return True

        def launch_agent(self, issue_num, expected_agent, *, trigger_source="orchestrator"):
            self.calls.append((issue_num, expected_agent, trigger_source))
            return (9876, "codex")

    runtime = LegacyRuntime()
    recovered = recover_orphaned_running_agents(
        max_relaunches=3,
        logger=logger,
        orchestrator=MagicMock(),
        runtime=runtime,
        load_all_mappings=lambda: {"88": "nexus-88-full"},
        load_launched_agents=lambda **_kwargs: {},
        orphan_recovery_last_attempt={},
        orphan_recovery_cooldown_seconds=0,
        resolve_project_for_issue=lambda issue_num, workflow_id=None: "nexus",
        resolve_repo_for_issue=lambda issue_num, default_project=None: "ghabs-org/nexus-arc",
        reconcile_closed_or_missing_issue=None,
    )

    assert recovered == 1
    assert runtime.calls == [("88", "developer", "orphan-recovery")]


def test_recover_orphaned_running_agents_honors_retry_guard():
    logger = MagicMock()
    runtime = MagicMock()
    runtime.get_workflow_state.return_value = None
    runtime.get_expected_running_agent.return_value = "developer"
    runtime.is_process_running.return_value = False
    runtime.is_pid_alive.return_value = False
    runtime.is_issue_open.return_value = True
    runtime.should_retry_dead_agent.return_value = True
    runtime.should_retry.return_value = False

    recovered = recover_orphaned_running_agents(
        max_relaunches=3,
        logger=logger,
        orchestrator=MagicMock(),
        runtime=runtime,
        load_all_mappings=lambda: {"88": "nexus-88-full"},
        load_launched_agents=lambda **_kwargs: {},
        orphan_recovery_last_attempt={},
        orphan_recovery_cooldown_seconds=0,
        resolve_project_for_issue=lambda issue_num, workflow_id=None: "nexus",
        resolve_repo_for_issue=lambda issue_num, default_project=None: "ghabs-org/nexus-arc",
        reconcile_closed_or_missing_issue=None,
    )

    assert recovered == 0
    runtime.launch_agent.assert_not_called()


def test_processor_startup_preserves_workflow_state_during_recovery(monkeypatch, tmp_path):
    import importlib.util
    from pathlib import Path

    from nexus.core.orchestration import nexus_core_helpers

    # Load a private processor instance without installing handlers or reading host state.
    host = MagicMock()
    host.load_launched_agents.return_value = {}
    host.load_tracked_issues.return_value = {}
    monkeypatch.setattr("nexus.core.config.bootstrap.initialize_runtime", MagicMock())
    monkeypatch.setattr("nexus.core.orchestration.ai_orchestrator.get_orchestrator", MagicMock())
    monkeypatch.setattr(
        "nexus.core.state_manager.HostStateManager.load_launched_agents", host.load_launched_agents
    )
    monkeypatch.setattr(
        "nexus.core.inbox.inbox_persistence_service.load_json_state_file", MagicMock(return_value={})
    )
    monkeypatch.setattr("logging.basicConfig", MagicMock())
    monkeypatch.setattr(nexus_core_helpers, "setup_event_handlers", MagicMock())
    path = Path(__file__).parents[1] / "src" / "inbox_processor.py"
    spec = importlib.util.spec_from_file_location("isolated_processor", path)
    processor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(processor)

    mappings = {"42": "wf-42", "43": "wf-43"}
    approvals = {"42": "pending"}
    state = MagicMock()
    state.load_all_mappings.side_effect = mappings.copy
    state.remove_mapping.side_effect = mappings.pop
    state.clear_pending_approval.side_effect = approvals.pop
    orchestrator = MagicMock()
    runtime = orchestrator._runtime
    runtime.get_workflow_state.return_value = "RUNNING"
    runtime.get_expected_running_agent.return_value = "developer"
    runtime.is_process_running.return_value = False
    runtime.is_issue_open.side_effect = lambda issue, repo: issue == "43"
    runtime.launch_agent.return_value = (123, "test")

    processor.HostStateManager = host
    processor.BASE_DIR = str(tmp_path)
    processor.NEXUS_CORE_STORAGE_DIR = str(tmp_path)
    processor._get_wf_state = lambda: state
    processor._get_process_orchestrator = lambda: orchestrator
    processor._resolve_project_for_issue = lambda *a, **kw: "sample"
    processor._resolve_repo_for_issue = lambda *a, **kw: "sample/repo"
    processor._build_startup_workflow_payload_loader = lambda **kw: lambda issue: None
    processor._startup_reconcile_openclaw_affinity = MagicMock()
    processor._recover_unmapped_issues_from_completions = MagicMock(return_value=0)
    processor._orphan_recovery_last_attempt = {}
    processor.clear_launch_guard = MagicMock()
    processor.get_inbox_storage_backend = lambda: "filesystem"
    processor._run_processor_loop = MagicMock()
    processor._record_polling_failure = MagicMock()
    processor._clear_polling_failures = MagicMock()

    processor.main()

    processor._record_polling_failure.assert_not_called()
    assert mappings == {"42": "wf-42", "43": "wf-43"}
    assert approvals == {"42": "pending"}
    runtime.launch_agent.assert_called_once_with(
        "43", "developer", trigger_source="orphan-recovery", repo_override="sample/repo"
    )

    # The periodic callback still reconciles closed issues.
    processor._run_processor_loop.call_args.kwargs["check_stuck_agents"]()
    processor._record_polling_failure.assert_not_called()
    assert mappings == {"43": "wf-43"}
    assert approvals == {}
