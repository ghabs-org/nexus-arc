#!/usr/bin/env python3
"""
Nexus Webhook Server - Receives and processes Git webhook events

This service replaces the polling-based Git comment checking with
real-time webhook event processing for faster response times.

Event handlers:
- issues.opened: Convert Git issue to markdown task in .nexus/inbox/<project>/ for triage
- issue_comment.created: Detect workflow completion and chain to next agent
- pull_request.opened/synchronized: Notify about new PRs
- pull_request_review.submitted: Notify about PR reviews
"""

import asyncio
import html
import logging
import os
import time
from datetime import UTC, datetime
from hmac import compare_digest
from urllib.parse import quote, urlencode

import requests
from flask import Flask, jsonify, make_response, redirect, request, send_from_directory
from werkzeug.exceptions import NotFound

from nexus.core.config.bootstrap import initialize_runtime

initialize_runtime(configure_logging=False)

try:
    from flask_socketio import SocketIO
except ImportError:

    class SocketIO:  # type: ignore[no-redef]
        """Minimal fallback used when flask-socketio is unavailable (tests/dev)."""

        def __init__(self, app, *args, **kwargs):
            self.app = app

        def emit(self, *args, **kwargs):
            return None

        def run(self, app, *args, **kwargs):
            return app.run(*args, **kwargs)

from nexus.core.project.repo_utils import project_repos_from_config as _project_repos
from src import auth_pages as _auth_pages
from nexus.core.workspace import WorkspaceManager

from nexus.core.config import (
    BASE_DIR,
    DISCORD_TOKEN,
    NEXUS_ACCESS_SYNC_INTERVAL_MINUTES,
    NEXUS_AUTH_ENABLED,
    NEXUS_AUTH_SESSION_TTL_SECONDS,
    NEXUS_PUBLIC_BASE_URL,
    NEXUS_STORAGE_BACKEND,
    NEXUS_CORE_STORAGE_DIR,
    NEXUS_STORAGE_DSN,
    NEXUS_WORKFLOW_BACKEND,
    PROJECT_CONFIG,
    WEBHOOK_PORT,
    WEBHOOK_SECRET,
    TELEGRAM_TOKEN,
    get_default_project,
    get_repo,
    get_repos,
    get_inbox_dir,
    get_inbox_storage_backend,
    get_tasks_active_dir,
)
from nexus.core.integrations.inbox_queue import enqueue_task
from nexus.core.integrations.notifications import (
    emit_alert,
    send_notification,
)
from nexus.core.orchestration.plugin_runtime import (
    get_webhook_policy_plugin,
    get_workflow_state_plugin,
)
from nexus.core.orchestration.nexus_core_helpers import get_git_platform, get_workflow_definition_path
from nexus.core.orchestration.nexus_core_helpers import (
    can_access_issue_context,
    get_workflow_context,
    resolve_project_name_for_repo,
)
from nexus.core.runtime.agent_launcher import launch_next_agent
from nexus.core.user_manager import get_user_manager
from nexus.core.webhook.issue_service import handle_issue_opened_event as _handle_issue_opened_event
from nexus.core.webhook.comment_service import (
    handle_issue_comment_event as _handle_issue_comment_event,
)
from nexus.core.webhook.pr_service import (
    evaluate_issue_close_for_pr_merge,
    handle_pull_request_event as _handle_pull_request_event,
)
from nexus.core.webhook.pr_review_service import (
    handle_pull_request_review_event as _handle_pull_request_review_event,
)
from nexus.core.webhook.http_service import process_webhook_request as _process_webhook_request
from nexus.core.auth import (
    build_setup_completed_chat_message as _svc_build_setup_completed_chat_message,
)
from nexus.core.auth import (
    complete_github_oauth as _svc_complete_github_oauth,
)
from nexus.core.auth import (
    complete_gitlab_oauth as _svc_complete_gitlab_oauth,
)
from nexus.core.auth import (
    complete_linkedin_oauth as _svc_complete_linkedin_oauth,
)
from nexus.core.auth import (
    complete_x_oauth as _svc_complete_x_oauth,
)
from nexus.core.auth import (
    complete_meta_oauth as _svc_complete_meta_oauth,
)
from nexus.core.auth import (
    format_login_session_ref as _svc_format_login_session_ref,
)
from nexus.core.auth import (
    get_provider_account_login_status as _svc_get_provider_account_login_status,
)
from nexus.core.auth import (
    get_session_and_setup_status as _svc_get_session_and_setup_status,
)
from nexus.core.auth import (
    refresh_stale_access_grants as _svc_refresh_stale_access_grants,
)
from nexus.core.auth import (
    resolve_login_session_id as _svc_resolve_login_session_id,
)
from nexus.core.auth import (
    start_provider_account_login as _svc_start_provider_account_login,
)
from nexus.core.auth import (
    submit_provider_account_login_code as _svc_submit_provider_account_login_code,
)
from nexus.core.auth import (
    start_oauth_flow as _svc_start_oauth_flow,
)
from nexus.core.auth import (
    store_ai_provider_keys as _svc_store_ai_provider_keys,
)
from nexus.core.auth.credential_store import get_auth_session as _svc_get_auth_session
from nexus.core.auth.credential_store import get_auth_session_by_state as _svc_get_auth_session_by_state
from nexus.core.auth import browser_login as _browser_login
from nexus.core.auth import desktop_login as _desktop_login  # noqa: E402 - runtime bootstrap above
from nexus.core.auth.desktop_routes import install_desktop_login_routes  # noqa: E402
from nexus.core.auth import subscription_accounts as _subscription_accounts
from nexus.core.runtime_mode import is_issue_process_running
from nexus.plugins.builtin.git_webhook_policy_plugin import (
    unsigned_webhooks_allowed,
    webhook_secret_set,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
    force=True,
)
logger = logging.getLogger(__name__)

def _resolve_visualizer_static_folder() -> str:
    module_static = os.path.join(os.path.dirname(__file__), "static")
    fallback_static = "/app/src/static"
    candidates = (module_static, fallback_static)
    for candidate in candidates:
        visualizer_file = os.path.join(candidate, "visualizer.html")
        if os.path.isfile(visualizer_file):
            return candidate
    return module_static


_VISUALIZER_STATIC_FOLDER = _resolve_visualizer_static_folder()
if not os.path.isfile(os.path.join(_VISUALIZER_STATIC_FOLDER, "visualizer.html")):
    logger.warning(
        "Visualizer asset missing; expected visualizer.html under %s",
        _VISUALIZER_STATIC_FOLDER,
    )

app = Flask(__name__, static_folder=_VISUALIZER_STATIC_FOLDER)
_socketio_async_mode = str(os.getenv("NEXUS_SOCKETIO_ASYNC_MODE", "eventlet")).strip().lower()
if _socketio_async_mode not in {"threading", "eventlet", "gevent", "gevent_uwsgi"}:
    _socketio_async_mode = "threading"
socketio = SocketIO(app, async_mode=_socketio_async_mode, cors_allowed_origins="*")


def _env_flag(name: str, default: bool = False) -> bool:
    raw = str(os.getenv(name, "true" if default else "false")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _cli_auth_mode() -> str:
    mode = str(os.getenv("NEXUS_CLI_AUTH_MODE", "account")).strip().lower()
    return mode if mode in {"account", "api-key", "auto"} else "account"


def _allow_api_keys_in_web_setup() -> bool:
    return _cli_auth_mode() != "account"


def _oauth_provider_configured(provider: str) -> bool:
    normalized = str(provider or "").strip().lower()
    if normalized == "instagram":
        normalized = "meta"
    if normalized == "github":
        return bool(
            str(os.getenv("NEXUS_GITHUB_CLIENT_ID", "")).strip()
            and str(os.getenv("NEXUS_GITHUB_CLIENT_SECRET", "")).strip()
        )
    if normalized == "gitlab":
        return bool(
            str(os.getenv("NEXUS_GITLAB_CLIENT_ID", "")).strip()
            and str(os.getenv("NEXUS_GITLAB_CLIENT_SECRET", "")).strip()
        )
    from nexus.core.auth.social_apps import PREFIXES, configured
    if normalized in PREFIXES:
        return configured(normalized)
    return False


def _configured_oauth_providers() -> list[str]:
    providers: list[str] = []
    for provider in ("github", "gitlab", "linkedin", "x", "meta"):
        if _oauth_provider_configured(provider):
            providers.append(provider)
    return providers


def _default_oauth_provider(providers: list[str]) -> str:
    for preferred in ("gitlab", "github", "linkedin", "x", "meta"):
        if preferred in providers:
            return preferred
    return ""

# Track processed events to avoid duplicates
processed_events = set()
_last_acl_sync_at = 0.0
_WEB_SESSION_COOKIE_NAME = "nexus_web_session"
_WEB_SESSION_COOKIE_SECURE = NEXUS_PUBLIC_BASE_URL.lower().startswith("https://")
_WEB_SESSION_COOKIE_MAX_AGE_SECONDS = max(300, int(NEXUS_AUTH_SESSION_TTL_SECONDS))
_VISUALIZER_ENABLED = str(os.getenv("NEXUS_VISUALIZER_ENABLED", "true")).strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
_VISUALIZER_SHARED_TOKEN = str(os.getenv("NEXUS_VISUALIZER_SHARED_TOKEN", "")).strip()
_VISUALIZER_SHARED_TOKEN_COOKIE_NAME = "nexus_visualizer_token"
_VISUALIZER_SHARED_TOKEN_HEADER = "X-Nexus-Visualizer-Token"


def _run_acl_sync_if_due() -> None:
    global _last_acl_sync_at
    if not NEXUS_AUTH_ENABLED:
        return
    interval_seconds = max(60, int(NEXUS_ACCESS_SYNC_INTERVAL_MINUTES) * 60)
    now = time.time()
    if _last_acl_sync_at and (now - _last_acl_sync_at) < interval_seconds:
        return
    try:
        result = _svc_refresh_stale_access_grants(limit=200)
        _last_acl_sync_at = now
        if int(result.get("processed") or 0) > 0:
            logger.info("Auth ACL sync: %s", result)
    except Exception as exc:
        logger.warning("Periodic ACL sync failed: %s", exc)


def _safe_next_path(raw_path: str | None, *, default: str = "/visualizer") -> str:
    # Browsers treat "\" like "/", so "/\evil.example" would leave this origin.
    return _browser_login.safe_return_path(raw_path, default=default)


def _parse_iso_utc(raw_value: str | None) -> datetime | None:
    value = str(raw_value or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _extract_session_id_from_request() -> str:
    for candidate in (
        request.args.get("session"),
        request.headers.get("X-Nexus-Session"),
        request.cookies.get(_WEB_SESSION_COOKIE_NAME),
    ):
        value = str(candidate or "").strip()
        if value:
            return value
    return ""


def _resolve_ready_web_session(session_id: str | None = None) -> tuple[str, dict | None]:
    candidate = str(session_id or _extract_session_id_from_request() or "").strip()
    if not candidate:
        return "", None
    try:
        payload = _svc_get_session_and_setup_status(candidate)
    except Exception as exc:
        logger.warning("Failed to resolve auth session %s: %s", candidate, exc)
        return "", None
    if not isinstance(payload, dict) or not payload.get("exists"):
        return "", None

    expires_at = _parse_iso_utc(payload.get("expires_at"))
    if expires_at and expires_at <= datetime.now(tz=UTC):
        return "", None
    if str(payload.get("status") or "").strip().lower() == "expired":
        return "", None

    setup = payload.get("setup")
    if not isinstance(setup, dict) or not bool(setup.get("ready")):
        return "", None
    resolved_session_id = str(payload.get("session_id") or "").strip() or candidate
    return resolved_session_id, payload


def _set_web_session_cookie(response, session_id: str, *, secure: bool = False) -> None:
    response.set_cookie(
        _WEB_SESSION_COOKIE_NAME,
        str(session_id),
        max_age=_WEB_SESSION_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        secure=secure or _WEB_SESSION_COOKIE_SECURE or request.is_secure or _browser_login.browser_cookie_requires_https(request.host),
        samesite="Lax",
        path="/",
    )


def _clear_web_session_cookie(response) -> None:
    response.set_cookie(
        _WEB_SESSION_COOKIE_NAME,
        "",
        expires=0,
        max_age=0,
        httponly=True,
        secure=_WEB_SESSION_COOKIE_SECURE,
        samesite="Lax",
        path="/",
    )


def _extract_visualizer_shared_token_from_request() -> str:
    auth_header = str(request.headers.get("Authorization", "")).strip()
    bearer_token = ""
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
    for candidate in (
        request.headers.get(_VISUALIZER_SHARED_TOKEN_HEADER),
        bearer_token,
        request.cookies.get(_VISUALIZER_SHARED_TOKEN_COOKIE_NAME),
    ):
        value = str(candidate or "").strip()
        if value:
            return value
    return ""


def _has_valid_visualizer_shared_token(raw_token: str | None = None) -> bool:
    expected = str(_VISUALIZER_SHARED_TOKEN or "").strip()
    if not expected:
        return False
    candidate = str(raw_token or _extract_visualizer_shared_token_from_request() or "").strip()
    if not candidate:
        return False
    return bool(compare_digest(candidate, expected))


def _set_visualizer_shared_token_cookie(response, token: str) -> None:
    response.set_cookie(
        _VISUALIZER_SHARED_TOKEN_COOKIE_NAME,
        str(token),
        max_age=_WEB_SESSION_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        secure=_WEB_SESSION_COOKIE_SECURE,
        samesite="Lax",
        path="/",
    )


def _clear_visualizer_shared_token_cookie(response) -> None:
    response.set_cookie(
        _VISUALIZER_SHARED_TOKEN_COOKIE_NAME,
        "",
        expires=0,
        max_age=0,
        httponly=True,
        secure=_WEB_SESSION_COOKIE_SECURE,
        samesite="Lax",
        path="/",
    )


def _resolve_visualizer_access() -> tuple[bool, str, str]:
    if not _VISUALIZER_ENABLED:
        return False, "disabled", ""
    if _VISUALIZER_SHARED_TOKEN and _has_valid_visualizer_shared_token():
        return True, "token", ""
    if NEXUS_AUTH_ENABLED:
        session_id, _payload = _resolve_ready_web_session()
        if session_id:
            return True, "session", session_id
        return False, "login-required", ""
    if _VISUALIZER_SHARED_TOKEN:
        return False, "token-required", ""
    return False, "unconfigured", ""


def _visualizer_login_redirect(next_path: str = "/visualizer"):
    safe_next = quote(_safe_next_path(next_path), safe="/")
    return redirect(f"/?next={safe_next}", code=302)


def _render_login_page(*, message_html: str = "", session_hint: str = "", next_path: str = "/visualizer"):
    if not session_hint:
        return _render_web_sign_in_page(next_path=next_path, message_html=message_html)
    providers = _configured_oauth_providers()
    preferred_provider = _default_oauth_provider(providers) or "github"
    ordered_providers = (
        providers
        if preferred_provider == "github"
        else sorted(providers, key=lambda item: (item != "gitlab", item))
    )
    if ordered_providers:
        options = "".join(
            f'<option value="{name}">{"GitHub" if name == "github" else "GitLab" if name == "gitlab" else name.title()}</option>'
            for name in ordered_providers
        )
        provider_field = (
            '<div><label class="field" for="provider">Continue with</label>'
            f'<select id="provider" name="provider" class="select">{options}</select></div>'
        )
    else:
        provider_field = (
            '<p class="status-line bad">No Git sign-in is configured yet. '
            "Set the GitHub or GitLab OAuth client ID and secret.</p>"
        )
    body = _auth_pages.render_field_form(
        action="/auth/start",
        method="get",
        title="Session reference",
        description="Finish the Git sign-in that <code>/login</code> started in Telegram or Discord.",
        field_name="session",
        field_label="Reference",
        placeholder="lsr_…",
        field_value=str(session_hint or "").strip(),
        submit_label="Continue",
        message_html=message_html,
        extra_fields_html=provider_field,
        aside_title="No reference yet?",
        aside_html=(
        "<p>Send <code>/login</code> to the Nexus bot in Telegram or Discord and continue with GitHub.</p>"
        "<p>When GitHub sign-in finishes, the reference is shown on your account page and in the chat. "
        "Copy it from there.</p>"
    ),
    )
    page = _auth_pages.render_page("Sign in", body, subline="Link your Git account to Nexus.")
    return page, 200, {"Content-Type": "text/html; charset=utf-8"}


def _render_visualizer_token_page(*, message_html: str = "", next_path: str = "/visualizer"):
    body = _auth_pages.render_field_form(
        action="/visualizer/access",
        hidden={"next": _safe_next_path(next_path)},
        title="Shared token",
        description="The workflow visualizer is protected by the token set in "
        "<code>NEXUS_VISUALIZER_SHARED_TOKEN</code>.",
        field_name="token",
        field_label="Token",
        field_type="password",
        placeholder="Paste the shared token",
        submit_label="Open visualizer",
        message_html=message_html,
        aside_title="From a script?",
        aside_html=(
            f"<p>Send the token in the <code>{html.escape(_VISUALIZER_SHARED_TOKEN_HEADER)}</code> header, "
            "or as <code>Authorization: Bearer …</code>.</p>"
        ),
    )
    page = _auth_pages.render_page("Visualizer access", body, subline="Watch Nexus workflows as they run.")
    return page, 200, {"Content-Type": "text/html; charset=utf-8"}


def _collect_visualizer_snapshot() -> list[dict]:
    """Return a best-effort snapshot of mapped workflows for visualizer bootstrap."""
    try:
        from nexus.core.integrations.workflow_state_factory import get_workflow_state
        from nexus.core.mermaid_render_service import build_mermaid_diagram
        from nexus.core.orchestration.plugin_runtime import get_workflow_state_plugin

        workflow_state = get_workflow_state()
        mappings = workflow_state.load_all_mappings() or {}
        if not isinstance(mappings, dict) or not mappings:
            return []

        workflow_plugin = get_workflow_state_plugin(
            storage_dir=NEXUS_CORE_STORAGE_DIR,
            storage_type=("postgres" if NEXUS_WORKFLOW_BACKEND == "postgres" else "file"),
            storage_config=(
                {"connection_string": NEXUS_STORAGE_DSN}
                if NEXUS_WORKFLOW_BACKEND == "postgres" and NEXUS_STORAGE_DSN
                else {}
            ),
            issue_to_workflow_id=lambda n: workflow_state.get_workflow_id(n),
            clear_pending_approval=lambda n: workflow_state.clear_pending_approval(n),
            cache_key="workflow:state-engine:visualizer-snapshot",
        )

        async def _load() -> list[dict]:
            records: list[dict] = []
            for issue_num, workflow_id in sorted(mappings.items(), key=lambda kv: str(kv[0])):
                try:
                    status = await workflow_plugin.get_workflow_status(str(issue_num))
                except Exception:
                    status = None

                records.append(
                    {
                        "issue": str(issue_num),
                        "workflow_id": str(workflow_id),
                        "status": status or {},
                        "diagram": (
                            build_mermaid_diagram(
                                list((status or {}).get("steps") or []),
                                str(issue_num),
                            )
                            if isinstance(status, dict) and status.get("steps")
                            else ""
                        ),
                    }
                )
            return records

        return asyncio.run(_load())
    except Exception as exc:
        logger.warning("Failed to collect visualizer snapshot: %s", exc)
        return []


# Register SocketIO emitter with HostStateManager for real-time transition broadcasting
try:
    from nexus.core.state_manager import set_socketio_emitter

    set_socketio_emitter(lambda event, data: socketio.emit(event, data, namespace="/visualizer"))
    logger.info("✅ SocketIO emitter registered with HostStateManager")
except Exception as _e:
    logger.warning(f"⚠️ Could not register SocketIO emitter: {_e}")


_reported_visualizer_refusals: set[str] = set()


@socketio.on("connect", namespace="/visualizer")
def _visualizer_socket_connect():
    allowed, mode, _session_id = _resolve_visualizer_access()
    if not allowed:
        # An open browser tab retries for ever, so only the first refusal is a warning.
        level = logging.DEBUG if mode in _reported_visualizer_refusals else logging.WARNING
        _reported_visualizer_refusals.add(mode)
        logger.log(level, "Visualizer Socket.IO rejected: access mode=%s", mode)
        return False
    logger.info("Visualizer Socket.IO client connected")


@socketio.on("disconnect", namespace="/visualizer")
def _visualizer_socket_disconnect():
    logger.info("Visualizer Socket.IO client disconnected")


def _get_webhook_policy():
    """Get framework webhook policy plugin."""
    return get_webhook_policy_plugin(cache_key="git-webhook-policy:webhook")


def _repo_to_project_key(repo_name: str) -> str:
    """Best-effort mapping from repository full_name to configured project key."""
    policy = _get_webhook_policy()
    return policy.resolve_project_key(
        repo_name,
        PROJECT_CONFIG,
        default_project=get_default_project(),
    )


def _effective_review_mode(repo_name: str) -> str:
    """Resolve effective merge review mode for a repo.

    Returns one of: manual, auto.
    """
    policy = _get_webhook_policy()
    return policy.resolve_review_mode(repo_name, PROJECT_CONFIG, default_mode="manual")


def _resolve_git_dir_for_repo(repo_name: str) -> str | None:
    project_key = _repo_to_project_key(repo_name)
    project_cfg = PROJECT_CONFIG.get(project_key, {})
    if not isinstance(project_cfg, dict):
        return None

    workspace_rel = str(project_cfg.get("workspace", "") or "").strip()
    if not workspace_rel:
        return None

    workspace_abs = os.path.join(BASE_DIR, workspace_rel)
    repo_basename = str(repo_name or "").strip().split("/")[-1]
    if not repo_basename:
        return None

    # Either workspace is the repo root, or repo lives under workspace/{repo}.
    if os.path.isdir(os.path.join(workspace_abs, ".git")):
        if os.path.basename(workspace_abs.rstrip(os.sep)) == repo_basename:
            return workspace_abs

    candidate = os.path.join(workspace_abs, repo_basename)
    if os.path.isdir(os.path.join(candidate, ".git")):
        return candidate
    return None


def _cleanup_worktree_for_issue(repo_name: str, issue_number: str) -> bool:
    git_dir = _resolve_git_dir_for_repo(repo_name)
    if not git_dir:
        logger.info(
            "Skipping webhook worktree cleanup for issue #%s: could not resolve git dir for %s",
            issue_number,
            repo_name,
        )
        return False

    return bool(
        WorkspaceManager.cleanup_worktree_safe(
            base_repo_path=git_dir,
            issue_number=str(issue_number),
            is_issue_agent_running=lambda value: is_issue_process_running(
                value, cache_key="runtime-ops:webhook"
            ),
            require_clean=True,
        )
    )


def _close_issue_for_pr_merge(repo_name: str, issue_number: str) -> bool:
    project_key = _repo_to_project_key(repo_name)
    try:
        workflow_plugin = _get_runtime_workflow_plugin()
        workflow_status = None
        if workflow_plugin and hasattr(workflow_plugin, "get_workflow_status"):
            workflow_status = asyncio.run(workflow_plugin.get_workflow_status(str(issue_number)))
        allowed, reason = evaluate_issue_close_for_pr_merge(workflow_status)
        if not allowed:
            logger.info(
                "Skipping webhook PR-merge issue close for issue #%s in %s: %s",
                issue_number,
                repo_name,
                reason,
            )
            return False

        platform = get_git_platform(repo_name, project_name=project_key)
        return bool(
            asyncio.run(
                platform.close_issue(
                    str(issue_number),
                    comment=f"Closed automatically after PR/MR merge in `{repo_name}`.",
                )
            )
        )
    except Exception as exc:
        logger.warning(
            "Failed webhook PR-merge issue close for issue #%s in %s: %s",
            issue_number,
            repo_name,
            exc,
        )
        return False


def _notify_lifecycle(message: str, *, dedup_key: str | None = None) -> bool:
    """Send lifecycle notification via abstract notifier, fallback to Telegram alert."""
    if send_notification(message):
        return True
    return emit_alert(
        message,
        severity="info",
        source="webhook_server",
        dedup_key=dedup_key,
    )


def _get_runtime_workflow_plugin():
    """Build workflow-state plugin for webhook-triggered manual resets."""
    from nexus.core.integrations.workflow_state_factory import get_workflow_state

    workflow_state = get_workflow_state()
    return get_workflow_state_plugin(
        storage_dir=NEXUS_CORE_STORAGE_DIR,
        storage_type=("postgres" if NEXUS_WORKFLOW_BACKEND == "postgres" else "file"),
        storage_config=(
            {"connection_string": NEXUS_STORAGE_DSN}
            if NEXUS_WORKFLOW_BACKEND == "postgres" and NEXUS_STORAGE_DSN
            else {}
        ),
        issue_to_workflow_id=lambda n: workflow_state.get_workflow_id(n),
        issue_to_workflow_map_setter=lambda n, w: workflow_state.map_issue(n, w),
        workflow_definition_path_resolver=get_workflow_definition_path,
        clear_pending_approval=lambda n: workflow_state.clear_pending_approval(n),
        cache_key="workflow:state-engine:webhook-runtime",
    )


def _reset_workflow_to_agent(issue_number: str, agent_ref: str) -> bool:
    """Realign workflow RUNNING step before manual webhook-driven launch."""
    try:
        workflow_plugin = _get_runtime_workflow_plugin()
    except Exception as exc:
        logger.warning(
            "Could not initialize workflow plugin for manual override reset issue #%s -> %s: %s",
            issue_number,
            agent_ref,
            exc,
        )
        return False

    try:
        return bool(
            asyncio.run(workflow_plugin.reset_to_agent_for_issue(str(issue_number), str(agent_ref)))
        )
    except Exception as exc:
        logger.warning(
            "Manual override reset failed for issue #%s -> %s: %s",
            issue_number,
            agent_ref,
            exc,
        )
        return False


def verify_signature(payload_body, signature_header, gitlab_token_header=None):
    """Verify Git webhook signature/token."""
    policy = _get_webhook_policy()
    verified = bool(
        policy.verify_signature(payload_body, signature_header, WEBHOOK_SECRET, gitlab_token_header)
    )
    if not verified:
        logger.error(
            "❌ Signature verification failed"
            if webhook_secret_set(WEBHOOK_SECRET)
            else "❌ Webhook event refused: set WEBHOOK_SECRET to receive events"
        )
    return verified


def handle_issue_opened(payload, event):
    """
    Handle issues.opened events.

    Converts Git issue into an inbox task (Postgres queue or filesystem inbox)
    for the inbox processor to route to the appropriate agent based on type.

    Agent types (abstract roles):
    - triage: Initial issue analysis and classification
    - escalation: High-priority/urgent issues (escalate to senior agent)
    - debug: Bug analysis and root cause

    The actual agent implementing each type is defined in the workflow YAML.
    """
    policy = _get_webhook_policy()
    return _handle_issue_opened_event(
        event=event,
        logger=logger,
        policy=policy,
        notify_lifecycle=_notify_lifecycle,
        emit_alert=emit_alert,
        project_config=PROJECT_CONFIG,
        base_dir=BASE_DIR,
        project_repos=_project_repos,
        get_repos=get_repos,
        get_tasks_active_dir=get_tasks_active_dir,
        get_inbox_dir=get_inbox_dir,
        get_inbox_storage_backend=get_inbox_storage_backend,
        enqueue_task=enqueue_task,
        cleanup_worktree_for_issue=_cleanup_worktree_for_issue,
    )


def handle_issue_comment(payload, event):
    """
    Handle issue_comment events.

    Detects workflow completion markers in comments and chains to next agent.
    """
    policy = _get_webhook_policy()
    from nexus.core.workflow_runtime.workflow_pr_monitor_service import check_and_notify_pr

    return _handle_issue_comment_event(
        event=event,
        logger=logger,
        policy=policy,
        processed_events=processed_events,
        launch_next_agent=launch_next_agent,
        check_and_notify_pr=check_and_notify_pr,
        reset_workflow_to_agent=_reset_workflow_to_agent,
    )


def handle_pull_request(payload, event):
    """Handle pull_request events (opened, synchronized, etc.)."""
    policy = _get_webhook_policy()
    return _handle_pull_request_event(
        event=event,
        logger=logger,
        policy=policy,
        notify_lifecycle=_notify_lifecycle,
        effective_review_mode=_effective_review_mode,
        launch_next_agent=launch_next_agent,
        cleanup_worktree_for_issue=_cleanup_worktree_for_issue,
        close_issue_for_issue=_close_issue_for_pr_merge,
    )


def handle_pull_request_review(payload, event):
    """Handle pull_request_review events."""
    return _handle_pull_request_review_event(event=event, logger=logger)


def _render_auth_message(title: str, body: str, *, status_code: int = 200, subline: str = ""):
    html_page = _auth_pages.render_message(title, body, status_code=status_code, subline=subline)
    return html_page, status_code, {"Content-Type": "text/html; charset=utf-8"}


def _render_ai_key_form(
    *,
    session_id: str,
    show_api_key_inputs: bool,
    copilot_checked: bool,
    show_copilot_option: bool,
    copilot_token_set: bool,
    codex_key_set: bool,
    claude_key_set: bool,
    codex_account_enabled: bool,
    claude_account_enabled: bool,
    copilot_account_enabled: bool,
    existing_keys_note: str,
    agy_account_enabled: bool = False,
    identity_rows: list[tuple[str, str]] | None = None,
    session_ref: str = "",
    opencode_key_set: bool = False,
) -> str:
    return _auth_pages.render_setup_form(
        session_id=session_id,
        show_api_key_inputs=show_api_key_inputs,
        copilot_checked=copilot_checked,
        show_copilot_option=show_copilot_option,
        copilot_token_set=copilot_token_set,
        codex_key_set=codex_key_set,
        claude_key_set=claude_key_set,
        account_flags={
            "claude": claude_account_enabled,
            "codex": codex_account_enabled,
            "agy": agy_account_enabled,
        },
        copilot_account_enabled=copilot_account_enabled,
        existing_keys_note=existing_keys_note,
        identity_rows=identity_rows,
        session_ref=session_ref,
        opencode_key_set=opencode_key_set,
    )


_AI_ACCOUNT_KEYS = ("claude", "codex", "agy")
_AI_ACCOUNT_LABELS = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}


def _setup_missing_items(setup: dict) -> list[str]:
    """What still blocks agent runs, in the words a person acts on."""
    missing: list[str] = []
    if not setup.get("git_provider_linked"):
        missing.append("Sign in with GitHub or GitLab (send /login to the bot)")
    elif not setup.get("org_verified"):
        missing.append("Membership of an allowed GitHub organisation")
    if not int(setup.get("project_access_count") or 0):
        missing.append("Access to a Nexus project (ask an admin to grant your team)")
    if not setup.get("ai_provider_ready"):
        missing.append("A connected AI account or an API key")
    return missing


def _render_setup_saved_page(*, session_id: str, ready: bool):
    payload = _svc_get_session_and_setup_status(session_id)
    setup = payload.get("setup") if isinstance(payload, dict) and isinstance(payload.get("setup"), dict) else {}
    session_ref = _svc_format_login_session_ref(session_id) or session_id
    identity = str(setup.get("github_login") or setup.get("gitlab_username") or "").strip()
    accounts = [(_AI_ACCOUNT_LABELS[key], bool(setup.get(f"{key}_account_enabled"))) for key in _AI_ACCOUNT_KEYS]
    connected = sum(1 for _name, on in accounts if on)
    body = _auth_pages.render_setup_saved(
        ready=ready,
        missing=[] if ready else _setup_missing_items(setup),
        accounts=accounts,
        projects=[str(item) for item in (setup.get("projects") or []) if str(item).strip()],
        setup_url=f"/auth/setup?session={quote(session_ref, safe='')}",
    )
    subline = (
        f"{'Signed in as ' + html.escape(identity) + ' · ' if identity else ''}"
        f"{connected} of {len(accounts)} AI accounts connected"
    )
    actions = '<a class="btn primary" href="/login?next=/">Open workspace</a>' if ready else ""
    return _auth_pages.render_page("Setup saved", body, subline=subline, account=identity, actions_html=actions)


def _render_account_setup_page(
    *,
    session_id: str,
    setup: dict | None,
    show_copilot_option: bool,
    copilot_checked: bool,
    connection: dict | None = None,
):
    """The account setup screen for a session that finished Git OAuth."""
    setup = setup if isinstance(setup, dict) else {}
    session_ref = _svc_format_login_session_ref(session_id) or session_id
    github_login = str(setup.get("github_login") or "").strip()
    gitlab_username = str(setup.get("gitlab_username") or "").strip()
    projects = [str(item) for item in (setup.get("projects") or []) if str(item).strip()]
    connected = sum(1 for key in _AI_ACCOUNT_KEYS if setup.get(f"{key}_account_enabled"))
    identity_rows: list[tuple[str, str]] = []
    if github_login:
        identity_rows.append(("GitHub", f"<strong>{html.escape(github_login)}</strong>"))
    if gitlab_username:
        identity_rows.append(("GitLab", f"<strong>{html.escape(gitlab_username)}</strong>"))
    identity_rows.append(
        (
            "Project access",
            html.escape(", ".join(projects)) if projects else '<span class="pill bad">None yet</span>',
        )
    )
    identity = github_login or gitlab_username
    subline = (
        f"{'Signed in as ' + html.escape(identity) + ' · ' if identity else ''}"
        f"{connected} of {len(_AI_ACCOUNT_KEYS)} AI accounts connected"
    )
    api_keys_allowed = _allow_api_keys_in_web_setup()
    note = (
        "Connected accounts are saved as soon as sign-in finishes. Save setup to keep changes "
        "to the Use switches"
        + (" and API keys." if api_keys_allowed else ".")
    )
    body = _render_ai_key_form(
        session_id=session_ref,
        show_api_key_inputs=api_keys_allowed,
        copilot_checked=copilot_checked,
        show_copilot_option=show_copilot_option,
        copilot_token_set=bool(setup.get("copilot_token_set")),
        codex_key_set=bool(setup.get("codex_key_set")),
        claude_key_set=bool(setup.get("claude_key_set")),
        codex_account_enabled=bool(setup.get("codex_account_enabled")),
        claude_account_enabled=bool(setup.get("claude_account_enabled")),
        copilot_account_enabled=bool(setup.get("copilot_account_enabled")),
        agy_account_enabled=bool(setup.get("agy_account_enabled")),
        opencode_key_set=bool(setup.get("opencode_key_set")),
        existing_keys_note=note,
        identity_rows=identity_rows,
        session_ref=session_ref,
    )
    social = [item for item in _browser_login.configured_identity_providers()
              if item["id"] in {"linkedin", "x", "meta"}]
    if social:
        links = "".join(
            '<a class="btn" href="/auth/start?' + urlencode({"session": session_ref, "provider": item["id"]})
            + '">Connect ' + item["label"] + '</a>' for item in social
        )
        body += ('<section class="setting" aria-labelledby="social-sign-in-h">'
                 '<div class="label"><h2 id="social-sign-in-h">Other sign-in accounts</h2>'
                 '<p>Connect a social account once to use it for future Nexus sign-ins.</p></div>'
                 '<div class="panel"><div class="row-actions">' + links + '</div>'
                 '<p class="note">Social accounts keep your existing project permissions. '
                 'Older connections need one reconnect to enable sign-in.</p></div></section>')
    if connection and connection["id"] == "copilot" and not connection["github_linked"]:
        github_available = any(item["id"] == "github" for item in _browser_login.configured_identity_providers())
        link = ("/auth/start?" + urlencode({"session": session_ref, "provider": "github"}))
        action = ('<a class="btn" href="' + html.escape(link, quote=True) + '">Link GitHub for Copilot</a>'
                  if github_available else '<p class="note">GitHub sign-in must be configured on this server first.</p>')
        body = ('<section class="setting" aria-labelledby="copilot-h"><div class="label">'
                '<h2 id="copilot-h">Copilot needs a linked GitHub account</h2></div>'
                '<div class="panel"><p>Link your GitHub account, then enable Copilot in Account setup.</p>'
                + action + '</div></section>' + body)
    return _auth_pages.render_page("Account setup", body, subline=subline, account=identity)


def _telegram_edit_message(*, chat_id: str, message_id: str, text: str) -> None:
    token = str(TELEGRAM_TOKEN or "").strip()
    if not token:
        return
    requests.post(
        f"https://api.telegram.org/bot{token}/editMessageText",
        json={
            "chat_id": chat_id,
            "message_id": int(message_id),
            "text": text,
            "disable_web_page_preview": True,
        },
        timeout=10,
    )


def _discord_edit_message(*, chat_id: str, message_id: str, text: str) -> None:
    token = str(DISCORD_TOKEN or "").strip()
    if not token:
        return
    requests.patch(
        f"https://discord.com/api/v10/channels/{quote(str(chat_id), safe='')}/messages/{quote(str(message_id), safe='')}",
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
        },
        json={"content": text},
        timeout=10,
    )


def _notify_onboarding_message(
    *,
    session_id: str,
    text: str,
) -> None:
    resolved_session_id = _svc_resolve_login_session_id(session_id)
    if not resolved_session_id:
        return
    try:
        record = _svc_get_auth_session(str(resolved_session_id))
    except Exception as exc:
        logger.warning(
            "Failed to load auth session %s for onboarding message update: %s",
            resolved_session_id,
            exc,
        )
        return
    if not record:
        return

    platform = str(record.chat_platform or "").strip().lower()
    chat_id = str(record.chat_id or "").strip()
    message_id = str(record.onboarding_message_id or "").strip()
    if not platform or not chat_id or not message_id:
        return

    try:
        if platform == "telegram":
            _telegram_edit_message(chat_id=chat_id, message_id=message_id, text=text)
            return
        if platform == "discord":
            _discord_edit_message(chat_id=chat_id, message_id=message_id, text=text)
            return
    except Exception as exc:
        logger.warning(
            "Failed to update onboarding message for session %s (%s:%s/%s): %s",
            resolved_session_id,
            platform,
            chat_id,
            message_id,
            exc,
        )



def _clear_browser_login_cookie(response):
    response.set_cookie(_browser_login.COOKIE_NAME, "", max_age=0, path="/auth",
                        httponly=True, secure=_WEB_SESSION_COOKIE_SECURE or request.is_secure,
                        samesite="Lax")
    return response


@app.route("/auth/studio/apps/<provider>", methods=["GET", "POST"])
def studio_social_app(provider):
    from nexus.core.auth import social_apps

    def reply(code, **data):
        return jsonify(data), code, {"Cache-Control": "no-store"}

    if provider not in social_apps.PREFIXES:
        return reply(404)
    sid = request.cookies.get(_WEB_SESSION_COOKIE_NAME)
    if not NEXUS_AUTH_ENABLED or not sid:
        return reply(401)
    try:
        owner = _browser_login.connection_owner(sid)
    except Exception:
        return reply(401)
    admins = os.getenv("NEXUS_OAUTH_APP_ADMINS", "").split(",")
    allowed = bool(owner) and owner in {value.strip() for value in admins}
    try:
        managed = social_apps.managed(provider)
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if not allowed or managed or not origin or not _browser_login.browser_login_origin_allowed(
                provider=provider, origin=origin, fetch_site=request.headers.get("Sec-Fetch-Site"),
            ):
                return reply(403)
            social_apps.save(provider, request.form.get("client_id", "").strip(),
                             request.form.get("secret", "").strip())
        registration = social_apps.credentials(provider)
        return reply(200, configured=all(registration), managed=managed,
                     client_id=registration[0] if allowed else None,
                     editable=allowed and not managed,
                     callback=_browser_login.onboarding._oauth_callback_url(provider))
    except ValueError:
        return reply(400)
    except Exception:
        return reply(503)


@app.route("/auth/studio/linkedin", methods=["GET", "POST"])
def studio_linkedin():
    """Cookie-bound status, explicit LinkedIn consent, or one read-only page check."""
    from nexus.connectors.linkedin import linkedin_connector_service as service, member_target
    from nexus.connectors.linkedin_targets import routes, target_for, verify_organization

    def reply(status, code=200, **details):
        return jsonify(status=status, **details), code, {"Cache-Control": "no-store"}

    sid = request.cookies.get(_WEB_SESSION_COOKIE_NAME)
    if not NEXUS_AUTH_ENABLED or not sid:
        return reply("sign_in_required", 401)
    try:
        owner = _browser_login.connection_owner(sid)
    except Exception:
        return reply("sign_in_required", 401)
    try:
        if not any(p["id"] == "linkedin" for p in _browser_login.configured_identity_providers()):
            return reply("not_configured")
        if request.method == "GET":
            account = service.get_auth_status(nexus_id=owner)
            status = "expired" if account.is_expired else "connected" if account.connected else "disconnected"
            personal = member_target(account)
            return reply(status, targets=list(routes().values()),
                         member_name=personal["name"] if personal else None)
        origin = request.headers.get("Origin")
        if not origin or not _browser_login.browser_login_origin_allowed(
            provider="linkedin", origin=origin, fetch_site=request.headers.get("Sec-Fetch-Site"),
        ):
            return reply("invalid_origin", 403)
        action = request.form.get("action")
        consent = request.form.get("organization_consent")
        if action == "connect" and consent in {"yes", "no", "member"}:
            result = _browser_login.start_studio_linkedin_connection(
                sid, organization_consent=consent == "yes", member_consent=consent == "member",
            )
            response = jsonify(authorization_url=result["authorization_url"])
            response.set_cookie(_browser_login.COOKIE_NAME, str(result["context"]),
                                max_age=int(result["max_age"]), path="/auth", httponly=True,
                                secure=_WEB_SESSION_COOKIE_SECURE or request.is_secure or
                                _browser_login.browser_callback_origin("linkedin")[0] == "https", samesite="Lax")
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        if action == "verify":
            target = target_for(request.form.get("workflow_id"))
            if target["urn"] != request.form.get("urn"):
                return reply("route_changed", 409)
            connection = service.get_connection(nexus_id=owner)
            if connection.is_expired:
                return reply("expired", 403)
            verify_organization(connection.access_token, target)
            return reply("verified", target=target)
        return reply("consent_or_action_required", 400)
    except Exception:
        return reply("unavailable", 503)


@app.route("/auth/browser/start", methods=["POST"])
def browser_login_start():
    """Start identity login without a chat account or a pasted session reference."""
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message("Auth disabled", "Auth is disabled.", status_code=404)
    provider = str(request.form.get("provider", "")).strip().lower()
    try:
        origin_matches = _browser_login.browser_login_origin_allowed(
            provider=provider, origin=request.headers.get("Origin"), fetch_site=request.headers.get("Sec-Fetch-Site"),
        )
    except ValueError:
        return _render_auth_message("Sign-in unavailable", "Check the server's public sign-in address and provider configuration.", status_code=400)
    if not origin_matches:
        return _render_auth_message("Sign-in error", "This page does not match the configured sign-in address. "
                                    "Ask your administrator to check the public callback address.", status_code=403)
    try:
        result = _browser_login.start_browser_login(
            provider=provider,
            next_path=_safe_next_path(request.form.get("next"), default="/"),
        )
    except Exception:
        return _render_auth_message("Sign-in unavailable", "This sign-in provider is unavailable. "
                                    '<a href="/login">Return to sign in</a>.', status_code=400)
    response = make_response(redirect(str(result["authorization_url"]), code=303))
    response.set_cookie(_browser_login.COOKIE_NAME, str(result["context"]),
                        max_age=int(result["max_age"]), path="/auth", httponly=True,
                        secure=_WEB_SESSION_COOKIE_SECURE or request.is_secure or _browser_login.browser_callback_origin(provider)[0] == "https", samesite="Lax")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _handle_browser_login_callback(provider: str):
    """Keep chat linking unchanged; web attempts require their browser context."""
    state = str(request.args.get("state", "")).strip()
    context = request.cookies.get(_browser_login.COOKIE_NAME, "")
    try:
        record = _svc_get_auth_session_by_state(state) if state else None
    except Exception:
        record = None
    if getattr(record, "chat_platform", None) not in {"web-login", "web-connect"} and (record or not context):
        return None
    try:
        attempt = _browser_login.validate_browser_callback(context=context, provider=provider, state=state)
        if request.args.get("error"):
            _browser_login.onboarding.update_auth_session(
                session_id=record.session_id, status="expired", oauth_state_hash="",
            )
            if provider == "linkedin" and request.args.get("error") == "unauthorized_scope_error":
                if attempt.get("member_consent"):
                    raise ValueError(
                        "LinkedIn denied personal publishing. Enable Share on LinkedIn in the app’s "
                        "Products tab, then reconnect with Publish as myself."
                    )
                raise ValueError(
                    "LinkedIn has not granted this app a requested permission. "
                    "In Connectors, try Profile only. For page publishing, check the app’s Community Management API access."
                )
            raise ValueError("Sign-in was cancelled. Please start again.")
        result = _browser_login.complete_browser_login(
            context=context, provider=provider, state=state,
            code=str(request.args.get("code", "")).strip(),
        )
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else "Sign-in could not complete. Please try again."
        response = make_response(_render_auth_message(
            "Sign-in error", html.escape(detail) + (
                ' <a href="/#connectors">Return to Connectors</a>.'
                if provider == "linkedin" and getattr(record, "chat_platform", None) == "web-connect"
                else ' <a href="/login">Return to sign in</a>.'
            ), status_code=400,
        ))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return _clear_browser_login_cookie(response)
    session_id = str(result["session_id"])
    status = _svc_get_session_and_setup_status(session_id)
    setup = status.get("setup") or {}
    if (setup.get("ready") or result.get("intent") == "connect"
            or _subscription_accounts.is_account_connection_destination(result["next"])
            or _desktop_login.is_authorization_destination(result["next"])):
        response = make_response(redirect(result["next"], code=303))
    else:
        page = _render_account_setup_page(
            session_id=session_id, setup=setup, show_copilot_option=provider == "github",
            copilot_checked=bool(setup.get("copilot_ready")),
        )
        response = make_response(page)
    _set_web_session_cookie(response, session_id, secure=_browser_login.browser_callback_origin(provider)[0] == "https")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return _clear_browser_login_cookie(response)


@app.route("/auth/start", methods=["GET"])
def auth_start():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message(
            "Auth disabled",
            "Auth onboarding is disabled in this environment.",
            status_code=404,
        )
    session_value = str(request.args.get("session", "")).strip()
    if not session_value:
        return _render_auth_message("Invalid request", "Missing <code>session</code> parameter.", status_code=400)
    resolved_session_id = _svc_resolve_login_session_id(session_value)
    if not resolved_session_id:
        return _render_auth_message("Invalid request", "Invalid <code>session</code> parameter.", status_code=400)
    configured_providers = _configured_oauth_providers()
    if not configured_providers:
        return _render_auth_message(
            "Sign-in error",
            (
                "OAuth is not configured. Set both client ID and client secret for "
                "GitHub and/or GitLab."
            ),
            status_code=400,
        )
    provider = str(request.args.get("provider", "")).strip().lower()
    if provider == "instagram":
        provider = "meta"
    if not provider:
        provider = _default_oauth_provider(configured_providers)
    if provider not in {"github", "gitlab", "linkedin", "x", "meta"}:
        return _render_auth_message(
            "Invalid request",
            "Unsupported <code>provider</code>. Use <code>github</code>, <code>gitlab</code>, <code>linkedin</code>, <code>x</code>, or <code>meta</code>.",
            status_code=400,
        )
    if provider in {"github", "gitlab"} and provider not in configured_providers:
        return _render_auth_message(
            "Sign-in error",
            f"{provider.title()} OAuth is not fully configured in this environment.",
            status_code=400,
        )
    try:
        record = _svc_get_auth_session(resolved_session_id)
        if getattr(record, "chat_platform", None) in {"web-login", "web-connect"}:
            result = _browser_login.start_browser_connection(
                session_id=resolved_session_id, provider=provider,
                next_path="/auth/setup?" + urlencode({"session": session_value}),
            )
            response = make_response(redirect(str(result["authorization_url"]), code=303))
            response.set_cookie(_browser_login.COOKIE_NAME, str(result["context"]),
                                max_age=int(result["max_age"]), path="/auth", httponly=True,
                                secure=_WEB_SESSION_COOKIE_SECURE or request.is_secure or _browser_login.browser_callback_origin(provider)[0] == "https", samesite="Lax")
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        oauth_url, _state = _svc_start_oauth_flow(session_value, provider=provider)
    except Exception as exc:
        _notify_onboarding_message(
            session_id=resolved_session_id,
            text=f"❌ OAuth start failed for {provider.title()}: {exc}\nRun /login to retry.",
        )
        return _render_auth_message("Sign-in error", f"Failed to start OAuth: <code>{exc}</code>", status_code=400)
    return redirect(oauth_url, code=302)


@app.route("/auth/github/callback", methods=["GET"])
def auth_github_callback():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message(
            "Auth disabled",
            "Auth onboarding is disabled in this environment.",
            status_code=404,
        )
    browser_response = _handle_browser_login_callback("github")
    if browser_response is not None:
        return browser_response
    code = str(request.args.get("code", "")).strip()
    state = str(request.args.get("state", "")).strip()
    oauth_error = str(request.args.get("error", "")).strip()
    if oauth_error:
        oauth_error_detail = str(
            request.args.get("error_description")
            or request.args.get("error_reason")
            or oauth_error
        ).strip()
        if state:
            try:
                session = _svc_get_auth_session_by_state(state)
                session_id = str(getattr(session, "session_id", "") or "").strip()
                if session_id:
                    _notify_onboarding_message(
                        session_id=session_id,
                        text=f"❌ GitHub OAuth failed: {oauth_error_detail}\nRun /login to retry.",
                    )
            except Exception:
                pass
        safe_detail = html.escape(oauth_error_detail, quote=True)
        return _render_auth_message("OAuth error", f"GitHub returned: <code>{safe_detail}</code>", status_code=400)
    if not code or not state:
        return _render_auth_message(
            "OAuth error",
            "Missing <code>code</code> or <code>state</code> in callback.",
            status_code=400,
        )
    try:
        result = _svc_complete_github_oauth(code=code, state=state)
    except Exception as exc:
        session_id = ""
        try:
            session = _svc_get_auth_session_by_state(state)
            session_id = str(getattr(session, "session_id", "") or "").strip()
        except Exception:
            session_id = ""
        if session_id:
            _notify_onboarding_message(
                session_id=session_id,
                text=f"❌ GitHub OAuth failed: {exc}\nRun /login to retry.",
            )
        return _render_auth_message("OAuth error", f"{exc}", status_code=400)

    source_nexus_id = str(result.get("source_nexus_id") or "").strip()
    resolved_nexus_id = str(result.get("nexus_id") or "").strip()
    if source_nexus_id and resolved_nexus_id and source_nexus_id != resolved_nexus_id:
        try:
            get_user_manager().merge_users(resolved_nexus_id, source_nexus_id)
        except Exception as exc:
            logger.warning(
                "Failed to merge UNI users after GitHub OAuth (source=%s, target=%s): %s",
                source_nexus_id,
                resolved_nexus_id,
                exc,
            )

    session_id = str(result.get("session_id") or "").strip()
    session_ref = _svc_format_login_session_ref(session_id)
    grants_count = int(result.get("grants_count") or 0)
    github_login = str(result.get("github_login") or "").strip()
    setup_payload = _svc_get_session_and_setup_status(session_id)
    setup = setup_payload.get("setup") if isinstance(setup_payload, dict) else {}
    page_html = _render_account_setup_page(
        session_id=session_id,
        setup=setup,
        show_copilot_option=True,
        copilot_checked=True,
    )
    _notify_onboarding_message(
        session_id=session_id,
        text=(
            "✅ GitHub OAuth linked successfully.\n"
            "Continue in the browser to save provider setup (API keys or account login), then run /setup-status (Discord) or /setup_status (Telegram)."
        ),
    )
    response = make_response(page_html)
    _set_web_session_cookie(response, session_id)
    return response


@app.route("/auth/gitlab/callback", methods=["GET"])
def auth_gitlab_callback():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message(
            "Auth disabled",
            "Auth onboarding is disabled in this environment.",
            status_code=404,
        )
    browser_response = _handle_browser_login_callback("gitlab")
    if browser_response is not None:
        return browser_response
    code = str(request.args.get("code", "")).strip()
    state = str(request.args.get("state", "")).strip()
    oauth_error = str(request.args.get("error", "")).strip()
    if oauth_error:
        oauth_error_detail = str(
            request.args.get("error_description")
            or request.args.get("error_reason")
            or oauth_error
        ).strip()
        if state:
            try:
                session = _svc_get_auth_session_by_state(state)
                session_id = str(getattr(session, "session_id", "") or "").strip()
                if session_id:
                    _notify_onboarding_message(
                        session_id=session_id,
                        text=f"❌ GitLab OAuth failed: {oauth_error_detail}\nRun /login to retry.",
                    )
            except Exception:
                pass
        safe_detail = html.escape(oauth_error_detail, quote=True)
        return _render_auth_message("OAuth error", f"GitLab returned: <code>{safe_detail}</code>", status_code=400)
    if not code or not state:
        return _render_auth_message(
            "OAuth error",
            "Missing <code>code</code> or <code>state</code> in callback.",
            status_code=400,
        )
    try:
        result = _svc_complete_gitlab_oauth(code=code, state=state)
    except Exception as exc:
        session_id = ""
        try:
            session = _svc_get_auth_session_by_state(state)
            session_id = str(getattr(session, "session_id", "") or "").strip()
        except Exception:
            session_id = ""
        if session_id:
            _notify_onboarding_message(
                session_id=session_id,
                text=f"❌ GitLab OAuth failed: {exc}\nRun /login to retry.",
            )
        return _render_auth_message("OAuth error", f"{exc}", status_code=400)

    source_nexus_id = str(result.get("source_nexus_id") or "").strip()
    resolved_nexus_id = str(result.get("nexus_id") or "").strip()
    if source_nexus_id and resolved_nexus_id and source_nexus_id != resolved_nexus_id:
        try:
            get_user_manager().merge_users(resolved_nexus_id, source_nexus_id)
        except Exception as exc:
            logger.warning(
                "Failed to merge UNI users after GitLab OAuth (source=%s, target=%s): %s",
                source_nexus_id,
                resolved_nexus_id,
                exc,
            )

    session_id = str(result.get("session_id") or "").strip()
    session_ref = _svc_format_login_session_ref(session_id)
    grants_count = int(result.get("grants_count") or 0)
    gitlab_username = str(result.get("gitlab_username") or "").strip()
    setup_payload = _svc_get_session_and_setup_status(session_id)
    setup = setup_payload.get("setup") if isinstance(setup_payload, dict) else {}
    copilot_ready = bool(isinstance(setup, dict) and setup.get("copilot_ready"))
    page_html = _render_account_setup_page(
        session_id=session_id,
        setup=setup,
        show_copilot_option=False,
        copilot_checked=copilot_ready,
    )
    _notify_onboarding_message(
        session_id=session_id,
        text=(
            "✅ GitLab OAuth linked successfully.\n"
            "Continue in the browser to save provider setup (API keys or account login), then run /setup-status (Discord) or /setup_status (Telegram)."
        ),
    )
    response = make_response(page_html)
    _set_web_session_cookie(response, session_id)
    return response


@app.route("/auth/linkedin/callback", methods=["GET"])
def auth_linkedin_callback():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message("Auth disabled", "Auth is disabled.", status_code=404)
    browser_response = _handle_browser_login_callback("linkedin")
    if browser_response is not None:
        return browser_response
    code = str(request.args.get("code", "")).strip()
    state = str(request.args.get("state", "")).strip()
    oauth_error = str(request.args.get("error", "")).strip()
    if oauth_error:
        detail = str(request.args.get("error_description") or oauth_error).strip()
        return _render_auth_message("OAuth error", f"LinkedIn returned: <code>{html.escape(detail)}</code>", status_code=400)
    if not code or not state:
        return _render_auth_message("OAuth error", "Missing <code>code</code> or <code>state</code>.", status_code=400)
    try:
        result = _svc_complete_linkedin_oauth(code=code, state=state)
    except Exception as exc:
        return _render_auth_message("OAuth error", f"LinkedIn login failed: <code>{html.escape(str(exc))}</code>", status_code=400)
    session_id = str(result.get("session_id") or "").strip()
    name = str(result.get("linkedin_name") or "").strip()
    urn = str(result.get("linkedin_author_urn") or "").strip()
    _notify_onboarding_message(
        session_id=session_id,
        text=f"✅ LinkedIn connected!\nName: {name}\nAuthor URN: `{urn}`",
    )
    return _render_auth_message(
        "LinkedIn connected",
        f"LinkedIn account connected for <strong>{html.escape(name)}</strong>.<br>You can close this window.",
    )


@app.route("/auth/x/callback", methods=["GET"])
def auth_x_callback():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message("Auth disabled", "Auth is disabled.", status_code=404)
    browser_response = _handle_browser_login_callback("x")
    if browser_response is not None:
        return browser_response
    code = str(request.args.get("code", "")).strip()
    state = str(request.args.get("state", "")).strip()
    oauth_error = str(request.args.get("error", "")).strip()
    if oauth_error:
        detail = str(request.args.get("error_description") or oauth_error).strip()
        return _render_auth_message("OAuth error", f"X returned: <code>{html.escape(detail)}</code>", status_code=400)
    if not code or not state:
        return _render_auth_message("OAuth error", "Missing <code>code</code> or <code>state</code>.", status_code=400)
    try:
        result = _svc_complete_x_oauth(code=code, state=state)
    except Exception as exc:
        return _render_auth_message("OAuth error", f"X login failed: <code>{html.escape(str(exc))}</code>", status_code=400)
    session_id = str(result.get("session_id") or "").strip()
    username = str(result.get("x_username") or "").strip()
    _notify_onboarding_message(
        session_id=session_id,
        text=f"✅ X (Twitter) connected! Username: @{username}",
    )
    return _render_auth_message(
        "X connected",
        f"X account <strong>@{html.escape(username)}</strong> connected.<br>You can close this window.",
    )


@app.route("/auth/meta/callback", methods=["GET"])
def auth_meta_callback():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message("Auth disabled", "Auth is disabled.", status_code=404)
    browser_response = _handle_browser_login_callback("meta")
    if browser_response is not None:
        return browser_response
    code = str(request.args.get("code", "")).strip()
    state = str(request.args.get("state", "")).strip()
    oauth_error = str(request.args.get("error", "")).strip()
    if oauth_error:
        detail = str(request.args.get("error_description") or oauth_error).strip()
        return _render_auth_message("OAuth error", f"Meta returned: <code>{html.escape(detail)}</code>", status_code=400)
    if not code or not state:
        return _render_auth_message("OAuth error", "Missing <code>code</code> or <code>state</code>.", status_code=400)
    try:
        result = _svc_complete_meta_oauth(code=code, state=state)
    except Exception as exc:
        return _render_auth_message("OAuth error", f"Meta login failed: <code>{html.escape(str(exc))}</code>", status_code=400)
    session_id = str(result.get("session_id") or "").strip()
    page_name = str(result.get("meta_page_name") or "").strip()
    ig_id = str(result.get("meta_ig_account_id") or "").strip()
    ig_note = f"\nInstagram account ID: `{ig_id}`" if ig_id else "\n⚠️ No Instagram Business account linked to this page."
    _notify_onboarding_message(
        session_id=session_id,
        text=f"✅ Meta connected!\nPage: {page_name}{ig_note}",
    )
    return _render_auth_message(
        "Meta connected",
        f"Meta page <strong>{html.escape(page_name)}</strong> connected.<br>{'Instagram account linked.' if ig_id else 'No Instagram Business account found.'}<br>You can close this window.",
    )


@app.route("/auth/ai-keys", methods=["POST"])
def auth_ai_keys():
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message(
            "Auth disabled",
            "Auth onboarding is disabled in this environment.",
            status_code=404,
        )
    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    session_id = str(request.form.get("session_id") or payload.get("session_id") or "").strip()
    codex_api_key = str(request.form.get("codex_api_key") or payload.get("codex_api_key") or "").strip()
    claude_api_key = str(
        request.form.get("claude_api_key") or payload.get("claude_api_key") or ""
    ).strip()
    copilot_github_token = str(
        request.form.get("copilot_github_token") or payload.get("copilot_github_token") or ""
    ).strip()
    opencode_api_key = str(
        request.form.get("opencode_api_key") or payload.get("opencode_api_key") or ""
    ).strip()
    raw_use_copilot = request.form.get("use_copilot")
    if raw_use_copilot is None:
        raw_use_copilot = payload.get("use_copilot")
    use_copilot = False
    if isinstance(raw_use_copilot, bool):
        use_copilot = raw_use_copilot
    elif raw_use_copilot is not None:
        use_copilot = str(raw_use_copilot).strip().lower() in {"1", "true", "yes", "on"}
    raw_use_codex_account = request.form.get("use_codex_account")
    if raw_use_codex_account is None:
        raw_use_codex_account = payload.get("use_codex_account")
    use_codex_account = None
    if isinstance(raw_use_codex_account, bool):
        use_codex_account = raw_use_codex_account
    elif raw_use_codex_account is not None:
        use_codex_account = str(raw_use_codex_account).strip().lower() in {"1", "true", "yes", "on"}
    raw_use_claude_account = request.form.get("use_claude_account")
    if raw_use_claude_account is None:
        raw_use_claude_account = payload.get("use_claude_account")
    use_claude_account = None
    if isinstance(raw_use_claude_account, bool):
        use_claude_account = raw_use_claude_account
    elif raw_use_claude_account is not None:
        use_claude_account = str(raw_use_claude_account).strip().lower() in {"1", "true", "yes", "on"}
    raw_use_agy_account = request.form.get("use_agy_account")
    if raw_use_agy_account is None:
        raw_use_agy_account = payload.get("use_agy_account")
    use_agy_account = None
    if isinstance(raw_use_agy_account, bool):
        use_agy_account = raw_use_agy_account
    elif raw_use_agy_account is not None:
        use_agy_account = str(raw_use_agy_account).strip().lower() in {"1", "true", "yes", "on"}
    raw_use_copilot_account = request.form.get("use_copilot_account")
    if raw_use_copilot_account is None:
        raw_use_copilot_account = payload.get("use_copilot_account")
    use_copilot_account = None
    if isinstance(raw_use_copilot_account, bool):
        use_copilot_account = raw_use_copilot_account
    elif raw_use_copilot_account is not None:
        use_copilot_account = str(raw_use_copilot_account).strip().lower() in {"1", "true", "yes", "on"}
    codex_supplied = ("codex_api_key" in request.form) or (
        isinstance(payload, dict) and "codex_api_key" in payload
    )
    claude_supplied = ("claude_api_key" in request.form) or (
        isinstance(payload, dict) and "claude_api_key" in payload
    )
    copilot_token_supplied = ("copilot_github_token" in request.form) or (
        isinstance(payload, dict) and "copilot_github_token" in payload
    )
    # The OpenCode key is that provider's login, so account mode still accepts it.
    opencode_supplied = ("opencode_api_key" in request.form) or (
        isinstance(payload, dict) and "opencode_api_key" in payload
    )
    api_keys_allowed = _allow_api_keys_in_web_setup()
    if (
        not api_keys_allowed
        and (codex_supplied or claude_supplied or copilot_token_supplied)
    ):
        return _render_auth_message(
            "Credential error",
            (
                "API key/token submission is disabled because "
                "<code>NEXUS_CLI_AUTH_MODE=account</code>. Use provider account login toggles instead."
            ),
            status_code=400,
        )
    if not session_id:
        return _render_auth_message(
            "Invalid request",
            "Field <code>session_id</code> is required.",
            status_code=400,
        )
    try:
        result = _svc_store_ai_provider_keys(
            session_id=session_id,
            codex_api_key=(codex_api_key if codex_supplied else None),
            claude_api_key=(claude_api_key if claude_supplied else None),
            copilot_github_token=(copilot_github_token if copilot_token_supplied else None),
            opencode_api_key=(opencode_api_key if opencode_supplied else None),
            allow_copilot=use_copilot,
            use_codex_account=use_codex_account,
            use_claude_account=use_claude_account,
            use_copilot_account=use_copilot_account,
            use_agy_account=use_agy_account,
        )
    except Exception as exc:
        _notify_onboarding_message(
            session_id=session_id,
            text=f"❌ Credential save failed: {exc}\nRetry from the web form or run /login again.",
        )
        return _render_auth_message("Credential error", f"{exc}", status_code=400)

    ready = bool(result.get("ready"))
    grants = int(result.get("project_access_count") or 0)
    _notify_onboarding_message(
        session_id=session_id,
        text=_svc_build_setup_completed_chat_message(session_id=session_id, ready=ready),
    )
    # The form posts the session reference; pages and the cookie use the session ID.
    resolved_session_id = _svc_resolve_login_session_id(session_id) or session_id
    response = make_response(_render_setup_saved_page(session_id=resolved_session_id, ready=ready))
    _set_web_session_cookie(response, resolved_session_id)
    return response


@app.route("/auth/setup", methods=["GET"])
def auth_setup():
    """Reopen account setup for a session that already finished Git OAuth."""
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message(
            "Auth disabled", "Auth onboarding is disabled in this environment.", status_code=404
        )
    connection = None
    connection_id = str(request.args.get("connection", "")).strip()
    if connection_id:
        try:
            connection = _subscription_accounts.account_setup_context(
                session_id=request.cookies.get(_WEB_SESSION_COOKIE_NAME, ""), provider=connection_id,
            )
        except ValueError as exc:
            return _render_auth_message("Unknown account", html.escape(str(exc)), status_code=400)
        except PermissionError:
            destination = _subscription_accounts.account_setup_destination(connection_id, request.args.get("next", "/"))
            response = make_response(redirect("/login?" + urlencode({"next": destination}), code=302))
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response
        except Exception:
            return _render_auth_message("Account service unavailable", "Try again shortly.", status_code=503)
    session_hint = (connection["session_id"] if connection else
                    str(request.args.get("session") or request.cookies.get(_WEB_SESSION_COOKIE_NAME) or "").strip())
    payload = _svc_get_session_and_setup_status(session_hint) if session_hint else {}
    expires_at = _parse_iso_utc(payload.get("expires_at")) if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or not payload.get("exists")
        or str(payload.get("status") or "") not in {"oauth_done", "completed"}
        or (expires_at is not None and expires_at <= datetime.now(tz=UTC))
    ):
        return _render_auth_message(
            "Session not found",
            "<p>This setup link has expired or the sign-in is not finished. "
            "Run <code>/login</code> in Telegram or Discord to get a new one.</p>",
            status_code=404,
        )
    session_id = str(payload.get("session_id") or session_hint)
    setup = payload.get("setup") if isinstance(payload.get("setup"), dict) else {}
    response = make_response(
        _render_account_setup_page(
            session_id=session_id,
            setup=setup,
            show_copilot_option=bool(setup.get("github_linked") or (connection and connection["id"] == "copilot" and connection["github_linked"])),
            copilot_checked=bool(setup.get("copilot_ready")),
            connection=connection,
        )
    )
    _set_web_session_cookie(response, session_id)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/auth/provider-connect/start", methods=["POST"])
def auth_provider_connect_start():
    if not NEXUS_AUTH_ENABLED:
        return jsonify({"status": "disabled", "message": "Auth onboarding is disabled."}), 404
    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    session_id = str(payload.get("session_id") or request.form.get("session_id") or "").strip()
    provider = str(payload.get("provider") or request.form.get("provider") or "codex").strip().lower()
    if not session_id:
        return jsonify({"status": "error", "message": "session_id is required"}), 400
    try:
        result = _svc_start_provider_account_login(session_id=session_id, provider=provider)
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc), "provider": provider}), 400
    return jsonify({"status": "ok", **result}), 200


@app.route("/auth/provider-connect/status", methods=["GET"])
def auth_provider_connect_status():
    if not NEXUS_AUTH_ENABLED:
        return jsonify({"status": "disabled", "message": "Auth onboarding is disabled."}), 404
    session_id = str(request.args.get("session_id", "")).strip()
    provider = str(request.args.get("provider", "codex")).strip().lower()
    if not session_id:
        return jsonify({"status": "error", "message": "session_id query param is required"}), 400
    result = _svc_get_provider_account_login_status(session_id=session_id, provider=provider)
    return jsonify({"status": "ok", **result}), 200


@app.route("/auth/provider-connect/submit-code", methods=["POST"])
def auth_provider_connect_submit_code():
    if not NEXUS_AUTH_ENABLED:
        return jsonify({"status": "disabled", "message": "Auth onboarding is disabled."}), 404
    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    session_id = str(payload.get("session_id") or request.form.get("session_id") or "").strip()
    provider = str(payload.get("provider") or request.form.get("provider") or "claude").strip().lower()
    authorization_code = str(
        payload.get("authorization_code") or request.form.get("authorization_code") or ""
    ).strip()
    if not session_id:
        return jsonify({"status": "error", "message": "session_id is required"}), 400
    if not authorization_code:
        return jsonify({"status": "error", "message": "authorization_code is required"}), 400
    try:
        result = _svc_submit_provider_account_login_code(
            session_id=session_id,
            provider=provider,
            authorization_code=authorization_code,
        )
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc), "provider": provider}), 400
    return jsonify({"status": "ok", **result}), 200


@app.route("/auth/result", methods=["GET"])
def auth_result():
    if not NEXUS_AUTH_ENABLED:
        return jsonify({"enabled": False, "status": "disabled"}), 200
    session_id = str(request.args.get("session", "")).strip()
    if not session_id:
        return jsonify({"status": "error", "message": "session query parameter is required"}), 400
    payload = _svc_get_session_and_setup_status(session_id)
    return jsonify(payload), 200


@app.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint."""
    _run_acl_sync_if_due()
    return jsonify({"status": "healthy", "service": "nexus-webhook", "version": "1.0.0"}), 200


@app.route("/api/v1", methods=["GET"])
def api_v1_index():
    """Minimal API discovery endpoint for runtime-safe client usage."""
    return (
        jsonify(
            {
                "status": "ok",
                "version": "v1",
                "service": "nexus-webhook",
                "endpoints": [
                    {
                        "method": "POST",
                        "path": "/api/v1/completion",
                        "description": "Submit step completion payload for orchestration processing.",
                    },
                    {
                        "method": "GET",
                        "path": "/api/v1/workflow-context/{issue_number}",
                        "description": (
                            "Read canonical workflow status and recent audit history "
                            "for an issue (requester-scoped authorization when auth is enabled)."
                        ),
                    },
                ],
            }
        ),
        200,
    )


@app.route("/api/v1/completion", methods=["POST"])
def api_v1_completion():
    """Persist-and-acknowledge completion endpoint (postgres backend).

    Agents POST their completion JSON here when ``NEXUS_STORAGE_BACKEND``
    is ``postgres``.  The payload is persisted to the ``nexus_completions``
    table and acknowledged with ``201 Created``.

    The orchestrator loop (``scan_and_process_completions``) handles
    auto-chaining separately — this endpoint only persists.
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
    except Exception:
        logger.warning("API v1 completion rejected: invalid JSON payload")
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    issue_number = str(data.get("issue_number", "")).strip()
    agent_type = str(data.get("agent_type", "")).strip()
    step_id = str(data.get("step_id", "")).strip()
    try:
        step_num = int(data.get("step_num", 0) or 0)
    except (TypeError, ValueError):
        step_num = 0

    logger.info(
        "📥 API v1 completion attempt: issue=%s agent=%s step_id=%s step_num=%s remote=%s",
        issue_number or "<missing>",
        agent_type or "<missing>",
        step_id or "<missing>",
        step_num,
        request.remote_addr or "<unknown>",
    )

    if not issue_number or not agent_type or not step_id or step_num <= 0:
        logger.warning(
            "API v1 completion rejected: missing required fields "
            "(issue=%s agent=%s step_id=%s step_num=%s)",
            issue_number or "<missing>",
            agent_type or "<missing>",
            step_id or "<missing>",
            step_num,
        )
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "issue_number, agent_type, step_id, and step_num are required",
                }
            ),
            400,
        )

    def _normalize_ref(value: str) -> str:
        return str(value or "").strip().lstrip("@").lower()

    # Strict server-side gate: requester can only complete the currently running step.
    try:
        from nexus.core.orchestration.nexus_core_helpers import get_workflow_status

        status = asyncio.run(get_workflow_status(issue_number))
    except Exception as exc:
        logger.error("Failed to resolve workflow status for completion gate: %s", exc, exc_info=True)
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Could not validate active workflow step for completion",
                }
            ),
            500,
        )

    if not isinstance(status, dict):
        logger.warning(
            "API v1 completion rejected: no active workflow status for issue #%s",
            issue_number,
        )
        return (
            jsonify(
                {
                    "status": "error",
                    "message": (
                        f"No active workflow status found for issue #{issue_number}; "
                        "completion rejected."
                    ),
                }
            ),
            409,
        )

    expected_agent = _normalize_ref(
        str(status.get("current_agent_type") or status.get("current_agent") or "")
    )
    expected_step_id = _normalize_ref(str(status.get("current_step_id") or ""))
    try:
        expected_step_num = int(status.get("current_step_num") or status.get("current_step") or 0)
    except (TypeError, ValueError):
        expected_step_num = 0

    if (
        _normalize_ref(agent_type) != expected_agent
        or _normalize_ref(step_id) != expected_step_id
        or int(step_num) != expected_step_num
    ):
        logger.warning(
            "API v1 completion rejected as stale for issue #%s: expected %s/%s/%s, got %s/%s/%s",
            issue_number,
            expected_agent or "<none>",
            expected_step_id or "<none>",
            expected_step_num,
            _normalize_ref(agent_type) or "<none>",
            _normalize_ref(step_id) or "<none>",
            int(step_num),
        )
        return (
            jsonify(
                {
                    "status": "stale",
                    "message": (
                        "Completion does not match currently running workflow step; rejected."
                    ),
                    "expected": {
                        "agent_type": expected_agent,
                        "step_id": expected_step_id,
                        "step_num": expected_step_num,
                    },
                    "received": {
                        "agent_type": _normalize_ref(agent_type),
                        "step_id": _normalize_ref(step_id),
                        "step_num": int(step_num),
                    },
                }
            ),
            409,
        )

    workflow_id = str(status.get("workflow_id") or "").strip()
    if workflow_id:
        data["workflow_id"] = workflow_id

    logger.info(
        "📬 API v1 completion received: issue #%s, agent=%s",
        issue_number,
        agent_type,
    )

    try:
        from nexus.core.completion_store import CompletionStore

        store = _get_completion_store()
        dedup_key = store.save(issue_number, agent_type, data)
        return (
            jsonify(
                {
                    "status": "created",
                    "issue_number": issue_number,
                    "agent_type": agent_type,
                    "dedup_key": dedup_key,
                }
            ),
            201,
        )
    except Exception as exc:
        logger.error("Failed to persist completion: %s", exc, exc_info=True)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/v1/workflow-context/<issue_number>", methods=["GET"])
def api_v1_workflow_context(issue_number: str):
    """Return canonical workflow context with requester-scoped authorization."""
    normalized_issue = str(issue_number or "").strip()
    if not normalized_issue.isdigit():
        return jsonify({"status": "error", "message": "issue_number must be numeric"}), 400

    try:
        audit_limit = int(str(request.args.get("audit_limit", "25")).strip())
    except (TypeError, ValueError):
        audit_limit = 25
    audit_limit = max(1, min(audit_limit, 200))

    try:
        context_payload = asyncio.run(get_workflow_context(normalized_issue, audit_limit=audit_limit))
    except Exception as exc:
        logger.error(
            "Failed to resolve workflow context for issue #%s: %s",
            normalized_issue,
            exc,
            exc_info=True,
        )
        return jsonify({"status": "error", "message": "Failed to resolve workflow context"}), 500

    if not isinstance(context_payload, dict):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"No active workflow status found for issue #{normalized_issue}",
                }
            ),
            404,
        )

    workflow_status = context_payload.get("workflow")
    if not isinstance(workflow_status, dict):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"No active workflow status found for issue #{normalized_issue}",
                }
            ),
            404,
        )

    metadata = workflow_status.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    project_name = str(request.args.get("project", "")).strip() or str(
        metadata.get("project_name") or metadata.get("project") or metadata.get("project_key") or ""
    ).strip()

    repo = str(request.args.get("repo", "")).strip() or str(
        metadata.get("repo")
        or metadata.get("repo_key")
        or metadata.get("git_repo")
        or metadata.get("repository")
        or ""
    ).strip()

    if not project_name and repo:
        project_name = str(resolve_project_name_for_repo(repo) or "").strip()
    if project_name and not repo:
        try:
            repo = str(get_repo(project_name) or "").strip()
        except Exception:
            repo = ""

    if NEXUS_AUTH_ENABLED:
        session_id, session_payload = _resolve_ready_web_session()
        if not session_id or not isinstance(session_payload, dict):
            return jsonify({"status": "error", "message": "Authentication required"}), 401

        requester_nexus_id = str(session_payload.get("nexus_id") or "").strip()
        allowed, reason = can_access_issue_context(
            nexus_id=requester_nexus_id,
            issue_number=normalized_issue,
            repo=repo,
            project_name=project_name or None,
        )
        if not allowed:
            logger.warning(
                "Workflow context denied: issue=%s requester=%s project=%s repo=%s reason=%s",
                normalized_issue,
                requester_nexus_id or "<missing>",
                project_name or "<unknown>",
                repo or "<unknown>",
                reason,
            )
            return jsonify({"status": "error", "message": "Forbidden"}), 403

    return (
        jsonify(
            {
                "status": "ok",
                "issue_number": normalized_issue,
                "project": project_name,
                "repo": repo,
                "context": context_payload,
            }
        ),
        200,
    )


def _get_completion_store():
    """Lazy-singleton for the CompletionStore."""
    if not hasattr(_get_completion_store, "_instance"):
        from nexus.core.completion_store import CompletionStore

        backend = NEXUS_STORAGE_BACKEND
        storage = None
        if backend == "postgres":
            from nexus.core.integrations.workflow_state_factory import get_storage_backend

            storage = get_storage_backend()

        _get_completion_store._instance = CompletionStore(
            backend=backend,
            storage=storage,
            base_dir=BASE_DIR,
        )
    return _get_completion_store._instance


@app.route("/webhook", methods=["POST"])
def webhook():
    """Main webhook endpoint for GitHub events."""
    _run_acl_sync_if_due()
    body, status = _process_webhook_request(
        payload_body=request.data,
        headers=dict(request.headers),
        payload_json=request.json,
        logger=logger,
        verify_signature=verify_signature,
        get_webhook_policy=_get_webhook_policy,
        handle_issue_opened=handle_issue_opened,
        handle_issue_comment=handle_issue_comment,
        handle_pull_request=handle_pull_request,
        handle_pull_request_review=handle_pull_request_review,
        emit_alert=emit_alert,
    )
    return jsonify(body), status


@app.route("/", methods=["GET"])
def index():
    """Root endpoint."""
    next_path = _safe_next_path(request.args.get("next"), default="/visualizer")
    allowed, mode, session_id = _resolve_visualizer_access()
    if allowed:
        response = make_response(redirect(next_path, code=302))
        if mode == "session" and session_id:
            _set_web_session_cookie(response, session_id)
        elif mode == "token":
            provided_token = _extract_visualizer_shared_token_from_request()
            if provided_token:
                _set_visualizer_shared_token_cookie(response, provided_token)
        return response

    if mode == "disabled":
        return _render_auth_message(
            "Visualizer disabled",
            "The visualizer is disabled (<code>NEXUS_VISUALIZER_ENABLED=false</code>).",
            status_code=404,
        )

    if mode == "token-required":
        response = make_response(_render_visualizer_token_page(next_path=next_path))
        _clear_visualizer_shared_token_cookie(response)
        return response

    if mode == "unconfigured":
        return _render_auth_message(
            "Visualizer locked",
            (
                "No access method is configured. "
                "Set <code>NEXUS_VISUALIZER_SHARED_TOKEN</code> or enable "
                "<code>NEXUS_AUTH_ENABLED=true</code>."
            ),
            status_code=503,
        )

    session_hint = str(request.args.get("session", "")).strip()
    ready_session_id, payload = _resolve_ready_web_session(session_hint or None)
    if ready_session_id and payload:
        response = make_response(redirect(next_path, code=302))
        _set_web_session_cookie(response, ready_session_id)
        return response

    info_message = ""
    if session_hint:
        info_message = (
            "<p><small>Session found but setup is not ready yet. Complete OAuth + key setup first.</small></p>"
        )
    response = make_response(
        _render_login_page(
            message_html=info_message,
            session_hint=session_hint,
            next_path=next_path,
        )
    )
    if session_hint:
        _clear_web_session_cookie(response)
    return response


@app.route("/auth/subscription", methods=["GET"])
def auth_subscription():
    """Offer an existing subscription flow to the current Nexus account only."""
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message("Auth disabled", "Auth is disabled.", status_code=404)
    try:
        provider = _subscription_accounts.normalize_subscription_provider(request.args.get("provider", ""))
    except ValueError as exc:
        return _render_auth_message("Unknown subscription", html.escape(str(exc)), status_code=400)
    next_path = _safe_next_path(request.args.get("next"), default="/")
    try:
        account = _subscription_accounts.subscription_account_context(
            session_id=request.cookies.get(_WEB_SESSION_COOKIE_NAME, ""), provider=provider,
        )
    except PermissionError:
        destination = _subscription_accounts.subscription_destination(provider, next_path)
        response = make_response(redirect("/login?" + urlencode({"next": destination}), code=302))
    except Exception:
        response = make_response(_render_auth_message(
            "Account service unavailable", "Your Nexus account could not be loaded. Try again shortly.", status_code=503,
        ))
    else:
        response = make_response(_auth_pages.render_subscription_connection(
            account, continue_url="/login?" + urlencode({"next": next_path}),
        ))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _render_web_sign_in_page(*, next_path: str, message_html: str = ""):
    providers = _browser_login.configured_identity_providers()
    buttons = "".join(
        '<button class="btn ' + ('primary' if item["id"] == "github" else '')
        + '" type="submit" name="provider" value="' + item["id"] + '">Continue with '
        + item["label"] + '</button>' for item in providers
    )
    provider_section = (
        '<section class="setting login-providers" aria-labelledby="identity-login-h">'
        '<div class="label"><h2 id="identity-login-h">Your account</h2>'
        '<p>Sign in directly with a connected account.</p></div>'
        '<div class="panel"><form class="provider-actions" method="post" action="/auth/browser/start">'
        '<input type="hidden" name="next" value="' + html.escape(next_path, quote=True) + '">'
        + buttons + '</form><p class="note">GitHub and GitLab establish your Nexus identity. '
        'LinkedIn, X and Meta must first be connected from Account setup.</p></div></section>'
        if providers else '<p class="note">Direct sign-in is not configured on this server. '
        'Use an existing session reference below.</p>'
    )
    body = _auth_pages.render_field_form(
        action="/login",
        hidden={"next": next_path},
        title="Session reference",
        description="Paste the reference Nexus gave you to open your workspace on this site.",
        field_name="session",
        field_label="Reference",
        placeholder="lsr_…",
        submit_label="Sign in",
        message_html="",
    )
    subscription_buttons = "".join(
        '<a class="btn" href="' + html.escape(_subscription_accounts.subscription_destination(
            item["id"], _subscription_accounts.subscription_return_path(next_path)), quote=True)
        + '">Connect ' + item["label"] + '</a>' for item in _subscription_accounts.subscription_accounts()
    )
    subscription_buttons += "".join(
        '<a class="btn" href="' + html.escape(_subscription_accounts.account_setup_destination(
            item["id"], _subscription_accounts.subscription_return_path(next_path)), quote=True)
        + '">' + item["action"] + '</a>' for item in _subscription_accounts.account_setup_options()
    )
    subscriptions = ('<section class="setting" aria-labelledby="subscription-login-h">'
        '<div class="label"><h2 id="subscription-login-h">AI accounts</h2>'
        '<p>Connect a subscription or configure an API key.</p></div><div class="panel">'
        '<div class="provider-actions">' + subscription_buttons + '</div>'
        '<p class="note">Sign in to Nexus first. Copilot uses a linked GitHub account; '
        'OpenCode requires its own API key. Provider plan limits and API billing apply.</p></div></section>')
    body = (message_html + provider_section + subscriptions
            + '<details class="login-reference"' + (' open' if not providers or message_html else '')
            + '><summary>Use a session reference instead</summary>' + body + '</details>')
    page = _auth_pages.render_page(
        "Sign in", body, subline="Open your Nexus workspace."
    )
    return page, 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                       "Referrer-Policy": _browser_login.FORM_REFERRER_POLICY}

@app.route("/login", methods=["GET", "POST"])
def web_login():
    """Exchange a ready auth session for this origin's HttpOnly session cookie.

    Apps proxied next to ``/auth`` on the same origin (e.g. Nexus Studio) send
    unauthenticated users here; ``next`` must be a same-origin path.
    """
    if not NEXUS_AUTH_ENABLED:
        return _render_auth_message(
            "Auth disabled",
            "Auth onboarding is disabled in this environment.",
            status_code=404,
        )
    next_path = _safe_next_path(request.values.get("next"), default="/")
    session_hint = str(request.values.get("session", "")).strip()
    ready_session_id, _payload = _resolve_ready_web_session(session_hint or None)
    if ready_session_id:
        response = make_response(redirect(next_path, code=302))
        _set_web_session_cookie(response, ready_session_id)
        return response
    message_html = (
        '<p class="status-line bad">Session not found, expired, or setup is not ready yet. '
        "Complete OAuth from <code>/login</code> first.</p>"
        if session_hint
        else ""
    )
    response = make_response(_render_web_sign_in_page(next_path=next_path, message_html=message_html))
    if session_hint:
        _clear_web_session_cookie(response)
    return response


@app.route("/visualizer/access", methods=["POST"])
def visualizer_access():
    """Exchange shared visualizer token for an HttpOnly cookie session."""
    if not _VISUALIZER_ENABLED:
        return _render_auth_message(
            "Visualizer disabled",
            "The visualizer is disabled (<code>NEXUS_VISUALIZER_ENABLED=false</code>).",
            status_code=404,
        )
    if not _VISUALIZER_SHARED_TOKEN:
        return _render_auth_message(
            "Token Access Disabled",
            "Shared-token access is disabled because <code>NEXUS_VISUALIZER_SHARED_TOKEN</code> is not set.",
            status_code=404,
        )

    payload = request.get_json(silent=True) if request.is_json else {}
    payload = payload if isinstance(payload, dict) else {}
    raw_next = request.form.get("next") or payload.get("next")
    next_path = _safe_next_path(raw_next, default="/visualizer")
    token = str(request.form.get("token") or payload.get("token") or "").strip()
    if not _has_valid_visualizer_shared_token(token):
        response = make_response(
            _render_visualizer_token_page(
                message_html="<p><small>Invalid token. Try again.</small></p>",
                next_path=next_path,
            )
        )
        response.status_code = 401
        _clear_visualizer_shared_token_cookie(response)
        return response

    response = make_response(redirect(next_path, code=302))
    _set_visualizer_shared_token_cookie(response, token)
    return response


@app.route("/visualizer", methods=["GET"], strict_slashes=False)
def visualizer():
    """Serve the real-time workflow visualizer dashboard."""
    allowed, mode, session_id = _resolve_visualizer_access()
    if not allowed:
        if mode == "disabled":
            return _render_auth_message(
                "Visualizer disabled",
                "The visualizer is disabled (<code>NEXUS_VISUALIZER_ENABLED=false</code>).",
                status_code=404,
            )
        if mode == "unconfigured":
            return _render_auth_message(
                "Visualizer locked",
                (
                    "No access method is configured. "
                    "Set <code>NEXUS_VISUALIZER_SHARED_TOKEN</code> or enable "
                    "<code>NEXUS_AUTH_ENABLED=true</code>."
                ),
                status_code=503,
            )
        response = make_response(_visualizer_login_redirect("/visualizer"))
        if mode == "login-required":
            _clear_web_session_cookie(response)
        if mode == "token-required":
            _clear_visualizer_shared_token_cookie(response)
        return response

    if request.args.get("session"):
        response = make_response(redirect("/visualizer", code=302))
    else:
        try:
            response = make_response(send_from_directory(app.static_folder, "visualizer.html"))
        except NotFound:
            visualizer_path = os.path.join(app.static_folder or "", "visualizer.html")
            logger.exception("Visualizer asset not found at %s", visualizer_path)
            return _render_auth_message(
                "Visualizer unavailable",
                (
                    "Visualizer assets could not be loaded. "
                    "Rebuild the image and ensure <code>src/static/visualizer.html</code> is present."
                ),
                status_code=503,
            )
    if mode == "session" and session_id:
        _set_web_session_cookie(response, session_id)
    elif mode == "token":
        provided_token = _extract_visualizer_shared_token_from_request()
        if provided_token:
            _set_visualizer_shared_token_cookie(response, provided_token)
    return response


@app.route("/visualizer/snapshot", methods=["GET"])
def visualizer_snapshot():
    """Return a snapshot payload for initial visualizer rendering."""
    allowed, mode, _session_id = _resolve_visualizer_access()
    if not allowed:
        if mode == "disabled":
            return jsonify({"status": "disabled", "message": "Visualizer is disabled."}), 404
        if mode == "unconfigured":
            return (
                jsonify(
                    {
                        "status": "locked",
                        "message": (
                            "No visualizer auth method configured. "
                            "Set NEXUS_VISUALIZER_SHARED_TOKEN or enable NEXUS_AUTH_ENABLED=true."
                        ),
                    }
                ),
                503,
            )
        return (
            jsonify(
                {
                    "status": "unauthorized",
                    "message": (
                        "Authentication required. Use /login or provide visualizer shared token "
                        f"via {_VISUALIZER_SHARED_TOKEN_HEADER}."
                    ),
                }
            ),
            401,
        )
    records = _collect_visualizer_snapshot()
    return (
        jsonify(
            {
                "count": len(records),
                "workflows": records,
            }
        ),
        200,
    )


def main():
    """Start the webhook server."""
    port = WEBHOOK_PORT
    logger.info(f"🚀 Starting webhook server on port {port}")

    # Initialize event handlers (including SocketIO bridge)
    try:
        from nexus.core.orchestration.nexus_core_helpers import setup_event_handlers

        setup_event_handlers()
        logger.info("✅ Event handlers initialized")
    except Exception as e:
        logger.warning(f"⚠️ Could not initialize event handlers: {e}")

    logger.info(f"📍 Webhook URL: http://localhost:{port}/webhook")
    logger.info(f"📊 Visualizer: http://localhost:{port}/visualizer")

    if not webhook_secret_set(WEBHOOK_SECRET):
        if unsigned_webhooks_allowed():
            logger.warning("⚠️ Unsigned webhook events are accepted from anyone who can reach this port")
        else:
            logger.info("WEBHOOK_SECRET is not set, so Git webhook events are refused")

    # Flask-SocketIO uses Werkzeug in threading mode. Auto-enable the safety
    # escape hatch there to prevent hard startup failures on runtime fallback.
    allow_unsafe_werkzeug = _env_flag("NEXUS_ALLOW_UNSAFE_WERKZEUG", default=False)
    async_mode = str(getattr(socketio, "async_mode", _socketio_async_mode)).strip().lower()
    if async_mode == "threading" and not allow_unsafe_werkzeug:
        logger.warning(
            "Socket.IO async mode 'threading' detected; enabling "
            "allow_unsafe_werkzeug to avoid startup failure."
        )
        allow_unsafe_werkzeug = True
    logger.info("Socket.IO async mode: %s", async_mode)

    host = os.getenv("NEXUS_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    socketio.run(
        app,
        host=host,
        port=port,
        debug=False,
        allow_unsafe_werkzeug=allow_unsafe_werkzeug,
    )


install_desktop_login_routes(
    app, enabled=lambda: NEXUS_AUTH_ENABLED,
    session_cookie_name=_WEB_SESSION_COOKIE_NAME, render_page=_auth_pages.render_page,
)


if __name__ == "__main__":
    main()
