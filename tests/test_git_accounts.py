"""Nexus acts only on GitHub and GitLab content from configured accounts."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nexus.adapters.git.base import Comment, PullRequest
from nexus.core import git_accounts, issue_finalize
from nexus.core.git_accounts import account_key, refusal_reason
from nexus.core.inbox.inbox_signal_probe_service import read_latest_structured_comment
from nexus.core.runtime import agent_launcher
from nexus.core.startup_recovery import reconcile_completion_signals_on_startup
from nexus.core.webhook.comment_service import handle_issue_comment_event
from nexus.core.webhook.http_service import process_webhook_request
from nexus.core.workflow_runtime import workflow_ops_service
from nexus.core.workflow_runtime.workflow_signal_sync import (
    extract_structured_completion_signals,
    normalize_agent_reference,
)
from nexus.plugins.builtin.git_webhook_policy_plugin import GitWebhookPolicyPlugin
from nexus.plugins.builtin.github_issue_cli_plugin import GitHubIssueCLIPlugin

ALLOWED, OTHER = 1001, 2002
ISSUE_URL = "https://github.com/acme/repo/issues/42"
COMPLETION = (
    "## Implementation Complete — developer\n\n"
    "**Step ID:** `develop`\n**Step Num:** 2\n\nReady for **@Reviewer**"
)
NO_LIST = pytest.param(None, id="missing-list"), pytest.param(" , ", id="empty-list")


@pytest.fixture(autouse=True)
def _accounts(monkeypatch):
    monkeypatch.setenv("NEXUS_ALLOWED_GITHUB_IDS", f"{ALLOWED}, 1003")
    monkeypatch.delenv("NEXUS_ALLOWED_GITLAB_IDS", raising=False)
    monkeypatch.setattr(git_accounts, "_logged", set())


def _set_list(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("NEXUS_ALLOWED_GITHUB_IDS")
    else:
        monkeypatch.setenv("NEXUS_ALLOWED_GITHUB_IDS", value)


def _user(identity, login="someone"):
    return {"id": identity, "login": login}


def _deliver(event_type, payload, *, header="X-GitHub-Event"):
    """Send one event through the real policy and return its result, launches and log."""
    launches, handled = [], []
    logger = MagicMock()

    def _handler(_payload, event):
        handled.append(event)
        return {"status": "handled"}

    def _comment(_payload, event):
        return handle_issue_comment_event(
            event=event,
            logger=logger,
            policy=GitWebhookPolicyPlugin(),
            processed_events=set(),
            launch_next_agent=lambda **kwargs: launches.append(kwargs) or (1, "tool"),
            check_and_notify_pr=lambda *_a: None,
        )

    result, status = process_webhook_request(
        payload_body=b"{}",
        headers={header: event_type},
        payload_json=payload,
        logger=logger,
        verify_signature=lambda *_a: True,
        get_webhook_policy=GitWebhookPolicyPlugin,
        handle_issue_opened=_handler,
        handle_issue_comment=_comment,
        handle_pull_request=_handler,
        handle_pull_request_review=_handler,
        emit_alert=MagicMock(),
    )
    assert status == 200
    return SimpleNamespace(result=result, launches=launches, handled=handled, logger=logger)


def _comment_payload(author, *, issue_author=ALLOWED, sender=None, action="created", **user):
    return {
        "action": action,
        "comment": {"id": 7, "body": COMPLETION, "user": _user(author, **user)},
        "issue": {"number": 42, "title": "Text of the issue", "user": _user(issue_author)},
        "repository": {"full_name": "acme/repo"},
        "sender": _user(sender or author),
    }


def _event_payload(kind, author, sender):
    content = {"number": 42, "title": "Text of the title", "body": "", "user": _user(author)}
    payload = {
        "action": "opened",
        "repository": {"full_name": "acme/repo"},
        "sender": _user(sender),
    }
    if kind == "pull_request_review":
        content["user"] = _user(ALLOWED)
        return payload | {"pull_request": content, "review": {"user": _user(author)}}
    return payload | {"issue" if kind == "issues" else kind: content}


def test_accounts_compare_by_platform_and_exact_id(monkeypatch):
    assert refusal_reason("github:1001") is None
    assert refusal_reason("github:1001", "github:1003") is None
    for account in ("github:100", "github:10011", "gitlab:1001", "github:", "", None):
        assert refusal_reason(account)
    assert refusal_reason("github:1001", "github:2002")
    assert refusal_reason()
    assert account_key("github", {"login": "octocat"}) == ""
    assert account_key("github", None) == ""

    monkeypatch.setenv("NEXUS_ALLOWED_GITHUB_IDS", "octocat")
    assert "lists no account IDs" in refusal_reason("github:1001")


def test_allowed_comment_continues_the_workflow():
    delivery = _deliver("issue_comment", _comment_payload(ALLOWED))

    assert delivery.result["status"] == "agent_launched"
    assert delivery.launches[0]["next_agent"] == "reviewer"


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(_comment_payload(OTHER), id="on-an-issue-of-an-allowed-account"),
        pytest.param(_comment_payload(OTHER, login="nexus-bot-claude"), id="agent-like-name"),
        pytest.param(_comment_payload(ALLOWED, issue_author=OTHER), id="issue-of-another"),
        pytest.param(_comment_payload(ALLOWED, sender=OTHER), id="triggered-by-another"),
        pytest.param(_comment_payload(None), id="no-account-id"),
    ],
)
def test_comment_from_another_account_is_ignored(payload):
    delivery = _deliver("issue_comment", payload)

    assert delivery.result["status"] == "ignored"
    assert delivery.launches == []
    delivery.logger.warning.assert_called_once()
    line = str(delivery.logger.mock_calls)
    assert "Implementation Complete" not in line
    assert "Text of the issue" not in line
    assert f"github:{OTHER}" not in line


@pytest.mark.parametrize("author", [ALLOWED, OTHER])
def test_edited_comment_does_not_continue_the_workflow(author):
    delivery = _deliver("issue_comment", _comment_payload(ALLOWED, sender=author, action="edited"))

    assert delivery.result["status"] == "ignored"
    assert delivery.launches == []


@pytest.mark.parametrize("value", NO_LIST)
def test_comment_is_ignored_without_a_list(monkeypatch, value):
    _set_list(monkeypatch, value)

    delivery = _deliver("issue_comment", _comment_payload(ALLOWED))

    assert delivery.result["status"] == "ignored"
    assert delivery.launches == []
    assert "lists no account IDs" in str(delivery.logger.warning.call_args)


@pytest.mark.parametrize("kind", ["issues", "pull_request", "pull_request_review"])
def test_other_events_need_an_allowed_author_and_sender(kind):
    assert _deliver(kind, _event_payload(kind, ALLOWED, ALLOWED)).handled
    for author, sender in ((OTHER, OTHER), (OTHER, ALLOWED), (ALLOWED, OTHER)):
        delivery = _deliver(kind, _event_payload(kind, author, sender))
        assert delivery.handled == []
        assert "Text of the title" not in str(delivery.logger.mock_calls)


def test_gitlab_events_use_their_own_list(monkeypatch):
    def _note(author, action="create"):
        return {
            "object_kind": "note",
            "user": {"id": author, "username": "someone"},
            "object_attributes": {
                "id": 7,
                "note": COMPLETION,
                "noteable_type": "Issue",
                "author_id": ALLOWED,
                "action": action,
            },
            "issue": {"iid": 42, "author_id": ALLOWED},
            "project": {"path_with_namespace": "acme/repo"},
        }

    def _send(payload):
        return _deliver("Note Hook", payload, header="X-Gitlab-Event").result["status"]

    assert _send(_note(ALLOWED)) == "ignored"
    monkeypatch.setenv("NEXUS_ALLOWED_GITLAB_IDS", str(ALLOWED))
    assert _send(_note(ALLOWED)) == "agent_launched"
    assert _send(_note(OTHER)) == "ignored"
    assert _send(_note(ALLOWED, action="update")) == "ignored"


def _comment(author, body, name="someone"):
    return Comment(
        id=str(author),
        issue_id="42",
        author=name,
        body=body,
        created_at=datetime.now(UTC),
        url=ISSUE_URL,
        author_account=account_key("github", author),
    )


class _Platform:
    def __init__(self, *, issue_author=ALLOWED, comments=(), prs=()):
        self._issue = SimpleNamespace(author_account=account_key("github", issue_author))
        self._comments, self._prs = list(comments), list(prs)

    async def get_issue(self, _number):
        return self._issue

    async def get_comments(self, _number):
        return self._comments

    async def search_linked_prs(self, _number):
        return self._prs


@pytest.fixture
def launch(monkeypatch, tmp_path):
    """Launch an agent and return its prompt, or None when it was not started."""

    def _launch(platform, *, continuation=True):
        prompts = []

        class _Orchestrator:
            def invoke_agent(self, **kwargs):
                prompts.append(kwargs["agent_prompt"])
                return 1, "claude"

        stubs = {
            "_get_git_platform_client": lambda *_a, **_k: platform,
            "_resolve_requester_token_for_issue": lambda *_a: None,
            "_resolve_issue_workflow_status": lambda _url: None,
            "_ensure_agent_definition": lambda *_a, **_k: True,
            "_should_provision_worktree": lambda *_a, **_k: False,
            "get_orchestrator": lambda _config: _Orchestrator(),
            "auth_enabled": lambda: False,
            "record_agent_launch": lambda *_a, **_k: None,
        }
        for name, stub in stubs.items():
            monkeypatch.setattr(agent_launcher, name, stub)
        monkeypatch.setattr(agent_launcher.AuditStore, "audit_log", lambda *_a, **_k: None)
        agent_launcher.invoke_ai_agent(
            agents_dir=str(tmp_path),
            workspace_dir=str(tmp_path),
            issue_url=ISSUE_URL,
            tier_name="full",
            task_content="The task",
            continuation=continuation,
            agent_type="reviewer",
            project_name="nexus",
        )
        return prompts[0] if prompts else None

    return _launch


def test_prompt_contains_only_comments_from_allowed_accounts(launch):
    prompt = launch(
        _Platform(
            comments=[
                _comment(ALLOWED, "Finding of the last step"),
                _comment(OTHER, "Text from elsewhere", name="nexus-bot-claude"),
            ]
        )
    )

    assert "Finding of the last step" in prompt
    assert "Text from elsewhere" not in prompt
    assert "Do not read other comments" in prompt


def test_first_prompt_tells_the_agent_not_to_read_comments(launch):
    prompt = launch(_Platform(comments=[_comment(ALLOWED, "Earlier")]), continuation=False)

    assert "Do not read other comments" in prompt
    assert "Earlier" not in prompt


@pytest.mark.parametrize("issue_author", [OTHER, None])
def test_no_agent_starts_on_an_issue_of_another_account(launch, issue_author):
    assert launch(_Platform(issue_author=issue_author)) is None


@pytest.mark.parametrize("value", NO_LIST)
def test_no_agent_starts_without_a_list(monkeypatch, launch, value):
    _set_list(monkeypatch, value)

    assert launch(_Platform()) is None


def _reconcile_at_startup(tmp_path, comments):
    (tmp_path / "workflows").mkdir(exist_ok=True)
    workflow = tmp_path / "workflows" / "wf.json"
    workflow.write_text(
        json.dumps(
            {
                "state": "running",
                "steps": [
                    {
                        "step_num": 2,
                        "name": "develop",
                        "status": "running",
                        "agent": {"name": "developer"},
                    }
                ],
                "metadata": {"issue_url": ISSUE_URL, "project_name": "nexus"},
            }
        )
    )
    before = workflow.read_text()
    alerts = []
    logger = MagicMock()

    from nexus.core.workflow_runtime import workflow_signal_sync as patterns

    def _read_comment(issue_num, repo, project_name):
        return read_latest_structured_comment(
            issue_num=issue_num,
            repo=repo,
            project_name=project_name,
            get_git_platform=lambda *_a, **_k: _Platform(comments=comments),
            normalize_agent_reference=normalize_agent_reference,
            step_complete_comment_re=patterns._STEP_COMPLETE_COMMENT_RE,
            ready_for_comment_re=patterns._READY_FOR_COMMENT_RE,
            logger=logger,
        )

    reconcile_completion_signals_on_startup(
        logger=logger,
        emit_alert=lambda message, **_k: alerts.append(message),
        get_workflow_state_mappings=lambda: {"42": "wf"},
        nexus_core_storage_dir=str(tmp_path),
        normalize_agent_reference=normalize_agent_reference,
        extract_repo_from_issue_url=lambda _url: "acme/repo",
        read_latest_local_completion=lambda _issue: None,
        read_latest_structured_comment=_read_comment,
        is_terminal_agent_reference=lambda _agent: False,
    )
    assert workflow.read_text() == before
    return alerts


def test_startup_only_reports_an_allowed_comment(tmp_path):
    alerts = _reconcile_at_startup(tmp_path, [_comment(ALLOWED, COMPLETION)])

    assert len(alerts) == 1
    assert "No automatic state changes were made" in alerts[0]


def test_startup_skips_comments_from_other_accounts(monkeypatch, tmp_path):
    other = _comment(OTHER, COMPLETION.replace("Reviewer", "Writer"), name="nexus-bot-claude")

    assert _reconcile_at_startup(tmp_path, [other]) == []
    # A later comment from another account does not hide the one that counts.
    alerts = _reconcile_at_startup(tmp_path, [_comment(ALLOWED, COMPLETION), other])
    assert "reviewer" in alerts[0] and "writer" not in alerts[0]


@pytest.mark.parametrize("value", NO_LIST)
def test_startup_skips_comments_without_a_list(monkeypatch, tmp_path, value):
    _set_list(monkeypatch, value)

    assert _reconcile_at_startup(tmp_path, [_comment(ALLOWED, COMPLETION)]) == []


@pytest.mark.parametrize(("author", "completed"), [(ALLOWED, ["developer"]), (OTHER, [])])
async def test_reconcile_command_uses_only_allowed_comments(monkeypatch, author, completed):
    steps = []

    class _Workflow:
        def get_workflow_status(self, _issue):
            return {"state": "running"}

        def complete_step_for_issue(self, *, completed_agent_type, **_kwargs):
            steps.append(completed_agent_type)
            return {"ok": True}

    async def _no_completion(_issue):
        return None

    monkeypatch.setattr(workflow_ops_service, "get_workflow_state_plugin", lambda **_k: _Workflow())
    monkeypatch.setattr(workflow_ops_service, "_latest_completion_from_storage", _no_completion)
    row = {"id": 1, "body": COMPLETION, "authorAccount": account_key("github", author)}

    await workflow_ops_service.reconcile_issue_from_signals(
        issue_num="42",
        project_key="nexus",
        repo="acme/repo",
        get_issue_plugin=lambda _repo: SimpleNamespace(get_issue=lambda *_a: {"comments": [row]}),
        extract_structured_completion_signals=extract_structured_completion_signals,
        workflow_state_plugin_kwargs={},
        write_local_completion_from_signal=lambda *_a: "",
    )

    assert steps == completed


def test_linked_pull_request_needs_an_allowed_author(monkeypatch):
    def _pr(number, author):
        return PullRequest(
            id=str(number),
            number=number,
            title="Resolves #42",
            state="open",
            head_branch="change",
            base_branch="main",
            url=f"https://github.com/acme/repo/pull/{number}",
            author_account=account_key("github", author),
        )

    def _find(*prs):
        monkeypatch.setattr(
            issue_finalize, "get_git_platform", lambda *_a, **_k: _Platform(prs=prs)
        )
        return issue_finalize.find_existing_pr(
            project_name="nexus", repo="acme/repo", issue_number="42"
        )

    assert _find(_pr(1, OTHER)) is None
    assert _find(_pr(1, OTHER), _pr(2, ALLOWED)).endswith("/pull/2")


def test_gh_transport_reports_numeric_comment_authors(monkeypatch):
    plugin = GitHubIssueCLIPlugin({"repo": "acme/repo"})
    raw = [{"id": 1, "body": "Text", "user": _user(ALLOWED)}]

    def _run(cmd, **_kwargs):
        output = raw if cmd[1] == "api" else {"title": "Title", "comments": [{"body": "Text"}]}
        return SimpleNamespace(stdout=json.dumps(output))

    monkeypatch.setattr(plugin, "_use_api", lambda: False)
    monkeypatch.setattr(plugin, "_run_with_retry", _run)

    issue = plugin.get_issue("42", ["title", "comments"])

    assert issue["title"] == "Title"
    assert [row["authorAccount"] for row in issue["comments"]] == ["github:1001"]
