"""Minimal HTTP bridge for commanding Nexus ARC from OpenClaw."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

from nexus.core.command_bridge.models import CommandRequest, CommandResult, ReplyRequest
from nexus.core.command_bridge.reply_security import ReplyTokenError, validate_reply_token
from nexus.core.command_bridge.router import CommandRouter
from nexus.core.telegram.telegram_router_feedback_service import maybe_send_feedback_prompt_external

_logger = logging.getLogger(__name__)

# How far in the past or future a request timestamp may be (seconds).
_DEFAULT_REPLAY_WINDOW = 300


@dataclass
class CommandBridgeConfig:
    host: str = "127.0.0.1"
    port: int = 8091
    auth_token: str = ""
    allowed_sources: list[str] | None = None
    allowed_sender_ids: list[str] | None = None
    require_authorized_sender: bool = False
    require_tls: bool = False
    replay_protection_enabled: bool = False
    replay_window_seconds: int = _DEFAULT_REPLAY_WINDOW
    reply_token_secret: str = ""


class _NonceCache:
    """Thread-safe in-memory nonce store for replay protection."""

    _CLEANUP_THRESHOLD = 500

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}  # nonce -> expiry unix timestamp

    def check_and_add(self, nonce: str, expiry: float) -> bool:
        """Return True if *nonce* is fresh (not seen before), False on replay."""
        now = time.time()
        with self._lock:
            if len(self._seen) >= self._CLEANUP_THRESHOLD:
                expired = [k for k, v in self._seen.items() if v < now]
                for k in expired:
                    del self._seen[k]
            if nonce in self._seen:
                return False
            self._seen[nonce] = expiry
            return True


_NONCE_CACHE = _NonceCache()


def create_command_bridge_app(
    router: CommandRouter,
    *,
    config: CommandBridgeConfig,
):
    """Create a WSGI app for the Nexus command bridge."""

    def _app(environ, start_response):
        try:
            method = str(environ.get("REQUEST_METHOD", "GET") or "GET").upper()
            path = str(environ.get("PATH_INFO", "/") or "/")
            if path == "/healthz":
                return _json_response(start_response, 200, {"ok": True})

            if path.startswith("/api/v1/"):
                tls_error = _check_tls(environ, config=config)
                if tls_error is not None:
                    return _json_response(
                        start_response,
                        tls_error[0],
                        {"error": tls_error[1], "error_code": tls_error[2]},
                    )
                auth_error = _authorize_request(environ, config=config)
                if auth_error is not None:
                    return _json_response(
                        start_response,
                        auth_error[0],
                        {"error": auth_error[1], "error_code": auth_error[2]},
                    )

            if method == "GET" and path == "/api/v1/capabilities":
                payload = router.get_capabilities()
                return _json_response(start_response, 200, payload)

            if method == "POST" and path == "/api/v1/commands/execute":
                payload = _load_json_body(environ)
                request = CommandRequest.from_dict(payload)
                allow_error = _validate_requester(request, config=config)
                if allow_error is not None:
                    return _json_response(
                        start_response,
                        403,
                        {"error": allow_error[0], "error_code": allow_error[1]},
                    )
                result = asyncio.run(router.execute(request))
                return _command_result_response(start_response, result)

            if method == "POST" and path == "/api/v1/commands/route":
                payload = _load_json_body(environ)
                request = CommandRequest.from_dict(payload)
                allow_error = _validate_requester(request, config=config)
                if allow_error is not None:
                    return _json_response(
                        start_response,
                        403,
                        {"error": allow_error[0], "error_code": allow_error[1]},
                    )
                result = asyncio.run(router.route(request))
                _maybe_dispatch_route_feedback_prompt_external(
                    router=router, request=request, result=result
                )
                return _command_result_response(start_response, result)

            if method == "POST" and path == "/api/v1/router/feedback-card":
                payload = _load_json_body(environ)
                telegram_user_id = str(payload.get("telegram_user_id") or "").strip()
                decision_id = str(payload.get("decision_id") or "").strip()
                if not telegram_user_id or not decision_id:
                    return _json_response(
                        start_response,
                        400,
                        {"ok": False, "error": "telegram_user_id and decision_id are required"},
                    )

                task_type = str(payload.get("task_type") or "").strip() or "unknown"
                selected_model = str(payload.get("selected_model") or "").strip() or "unknown"
                source_channel = (
                    str(payload.get("source_channel") or "openclaw").strip() or "openclaw"
                )
                source_message_id = str(payload.get("source_message_id") or "").strip() or None
                confidence = payload.get("confidence")
                classifier_source = str(payload.get("classifier_source") or "").strip() or None
                # The nexus-router plugin sends provenance_mode; shadow_mode is the older field.
                shadow_mode = bool(payload.get("shadow_mode")) or (
                    str(payload.get("provenance_mode") or "").strip().lower() == "shadow"
                )
                actual_model = str(payload.get("actual_model") or "").strip() or None
                pinned_model = str(payload.get("pinned_model") or "").strip() or None
                source_message_preview = (
                    str(payload.get("source_message_preview") or "").strip() or None
                )

                result_payload = {
                    "routing_feedback": {
                        "decision_id": decision_id,
                        "task_type": task_type,
                        "selected_model": selected_model,
                        "actual_model": actual_model,
                        "pinned_model": pinned_model,
                        "shadow_mode": shadow_mode,
                        "confidence": confidence,
                        "classifier_source": classifier_source,
                        "source_channel": source_channel,
                        "source_user_id": telegram_user_id,
                        "source_sender_name": str(payload.get("source_sender_name") or "").strip(),
                        "metadata": {
                            "origin": "openclaw-router-plugin",
                            "original_task": payload.get("original_task"),
                            "original_confidence": payload.get("original_confidence"),
                            "bridge": "command-bridge",
                            "source_message_preview": source_message_preview,
                        },
                    }
                }

                sent = asyncio.run(
                    maybe_send_feedback_prompt_external(
                        telegram_user_id=telegram_user_id,
                        feedback_config=getattr(
                            router.hands_free_deps, "router_feedback_config", None
                        ),
                        result=result_payload,
                        source_message_id=source_message_id,
                        source_channel=source_channel,
                    )
                )
                return _json_response(start_response, 200, {"ok": bool(sent)})

            if method == "GET" and path.startswith("/api/v1/workflows/"):
                workflow_id = path.rsplit("/", 1)[-1]
                payload = asyncio.run(router.get_workflow_status(workflow_id))
                status_code = 200 if payload.get("ok") else 404
                return _json_response(start_response, status_code, payload)

            if method == "GET" and path == "/api/v1/operator/runtime-health":
                payload = asyncio.run(router.get_runtime_health())
                return _json_response(start_response, 200 if payload.get("ok") else 500, payload)

            if method == "GET" and path == "/api/v1/operator/doctor":
                params = _query_params(environ)
                payload = asyncio.run(
                    router.get_doctor(
                        workflow_id=_str_param(params, "workflow_id"),
                        issue_number=_str_param(params, "issue_number"),
                        project_key=_str_param(params, "project_key"),
                        target=_str_param(params, "target"),
                        apply_fix=_bool_param(params, "fix"),
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 400, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/active":
                params = _query_params(environ)
                payload = asyncio.run(
                    router.get_active_workflows(limit=_int_param(params, "limit", 20))
                )
                return _json_response(start_response, 200 if payload.get("ok") else 500, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/recent-failures":
                params = _query_params(environ)
                payload = asyncio.run(
                    router.get_recent_failures(limit=_int_param(params, "limit", 20))
                )
                return _json_response(start_response, 200 if payload.get("ok") else 500, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/recent-incidents":
                params = _query_params(environ)
                payload = asyncio.run(
                    router.get_recent_incidents(limit=_int_param(params, "limit", 20))
                )
                return _json_response(start_response, 200 if payload.get("ok") else 500, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/status":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.operator_service.workflow_status(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/summary":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.get_workflow_summary(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/timeline":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.get_workflow_timeline(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/why-stuck":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.get_workflow_diagnosis(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/authorship-audit":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.get_workflow_authorship_audit(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/blockers":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.get_workflow_blockers(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/workflows/logs-context":
                params = _query_params(environ)
                workflow_id = _str_param(params, "workflow_id")
                issue_number = _str_param(params, "issue_number")
                if not workflow_id and not issue_number:
                    return _json_response(
                        start_response,
                        400,
                        {
                            "ok": False,
                            "error": "Missing query parameter: provide 'workflow_id' or 'issue_number'.",
                        },
                    )
                payload = asyncio.run(
                    router.get_workflow_logs_context(
                        workflow_id=workflow_id,
                        issue_number=issue_number,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 404, payload)

            if method == "GET" and path == "/api/v1/operator/git/identity":
                payload = asyncio.run(router.get_git_identity_status())
                return _json_response(start_response, 200 if payload.get("ok") else 500, payload)

            if method == "GET" and path == "/api/v1/operator/routing/explain":
                params = _query_params(environ)
                payload = asyncio.run(
                    router.explain_routing(
                        project_key=_str_param(params, "project_key") or "",
                        task_type=_str_param(params, "task_type") or "feature",
                        workflow_id=_str_param(params, "workflow_id"),
                        issue_number=_str_param(params, "issue_number"),
                        agent_name=_str_param(params, "agent_name"),
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 400, payload)

            if method == "GET" and path == "/api/v1/operator/routing/validate":
                params = _query_params(environ)
                payload = asyncio.run(
                    router.validate_routing(
                        project_key=_str_param(params, "project_key") or "",
                        task_type=_str_param(params, "task_type") or "feature",
                        workflow_id=_str_param(params, "workflow_id"),
                        issue_number=_str_param(params, "issue_number"),
                        agent_name=_str_param(params, "agent_name"),
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 400, payload)

            if method == "POST" and path == "/api/v1/social/linkedin/publish":
                payload = _load_json_body(environ)
                # Validate required fields
                content = payload.get("content")
                if not isinstance(content, str) or not content.strip():
                    return _json_response(
                        start_response,
                        400,
                        {"ok": False, "error": "content is required and must be non-empty"},
                    )
                campaign_id = payload.get("campaign_id") or payload.get("campaign") or None
                dry_run_raw = payload.get("dry_run", True)
                if isinstance(dry_run_raw, bool):
                    dry_run = dry_run_raw
                elif isinstance(dry_run_raw, str):
                    dry_run = dry_run_raw.strip().lower() in {"1", "true", "yes", "on"}
                else:
                    dry_run = bool(dry_run_raw)
                idempotency_key = payload.get("idempotency_key") or None
                nexus_id = payload.get("nexus_id") or None
                chat_platform = payload.get("chat_platform") or None
                chat_id = payload.get("chat_id") or None
                metadata = (
                    payload.get("metadata") if isinstance(payload.get("metadata"), dict) else None
                )

                # Fallback: use authenticated sender id header if available
                if not nexus_id and not (chat_platform and chat_id):
                    sender_hdr = (
                        environ.get("HTTP_X_SENDER_ID")
                        or environ.get("HTTP_X_OPENCLAW_SENDER_ID")
                        or ""
                    )
                    sender_hdr = str(sender_hdr).strip()
                    if sender_hdr:
                        # assume openclaw/telegram callers carry platform info
                        chat_id = chat_id or sender_hdr
                        chat_platform = (
                            chat_platform
                            or environ.get("HTTP_X_SENDER_PLATFORM")
                            or environ.get("HTTP_X_OPENCLAW_PLATFORM")
                            or None
                        )

                try:
                    from nexus.core.social_publish_linkedin import publish_linkedin_text
                    from nexus.core.trace_context import trace_span

                    principal_id = _linkedin_publish_principal(environ, nexus_id)
                    with trace_span(traceparent=environ.get("HTTP_TRACEPARENT")) as span:
                        result = publish_linkedin_text(
                            content=content,
                            campaign_id=campaign_id,
                            nexus_id=nexus_id,
                            chat_platform=chat_platform,
                            chat_id=chat_id,
                            dry_run=dry_run,
                            idempotency_key=idempotency_key,
                            metadata=metadata,
                            principal_id=principal_id,
                            actor_kind="operator" if principal_id else "user",
                        )
                    result = {**result, "trace_id": span.trace_id}
                except Exception as exc:
                    _logger.exception("LinkedIn publish handler failed")
                    return _json_response(
                        start_response,
                        500,
                        {"ok": False, "error": "internal_error", "error_detail": str(exc)},
                    )

                status = 200 if result.get("ok") else 400
                return _json_response(start_response, status, result)

            if method == "GET" and path == "/api/v1/operator/linkedin/auth-status":
                payload = asyncio.run(
                    router.operator_service.linkedin_auth_status(
                        headers=environ,
                    )
                )
                if payload.get("ok") and isinstance(payload.get("status"), dict):
                    payload = {**payload, **payload["status"]}
                return _json_response(start_response, 200 if payload.get("ok") else 400, payload)

            if method == "GET" and path == "/api/v1/operator/linkedin/profile/me":
                payload = asyncio.run(
                    router.operator_service.linkedin_profile_me(
                        headers=environ,
                    )
                )
                return _json_response(start_response, 200 if payload.get("ok") else 400, payload)

            if method == "GET" and path == "/api/v1/operator/run-as/grants":
                from nexus.connectors.run_as import run_as_authority

                params = _query_params(environ)
                grantor = _str_param(params, "grantor")
                grantee = _str_param(params, "grantee")
                include_expired = _bool_param(params, "include_expired")
                grants = run_as_authority.grants.list_for(grantor=grantor, grantee=grantee)
                if not include_expired:
                    now = datetime.now(tz=UTC)
                    grants = [g for g in grants if g.is_active(now)]
                return _json_response(
                    start_response,
                    200,
                    {"ok": True, "grants": [_serialize_grant(g) for g in grants]},
                )

            if method == "POST" and path == "/api/v1/operator/run-as/grants":
                from nexus.connectors.run_as import DelegationGrant, run_as_authority

                payload = _load_json_body(environ)
                grantor = str(payload.get("grantor") or "").strip()
                grantee = str(payload.get("grantee") or "").strip()
                raw_scopes = payload.get("scopes")
                if not grantor:
                    return _json_response(
                        start_response, 400, {"ok": False, "error": "grantor is required"}
                    )
                if not grantee:
                    return _json_response(
                        start_response, 400, {"ok": False, "error": "grantee is required"}
                    )
                if not isinstance(raw_scopes, list):
                    return _json_response(
                        start_response,
                        400,
                        {"ok": False, "error": "scopes must be a non-empty list of strings"},
                    )
                scopes = [str(s).strip() for s in raw_scopes if isinstance(s, str) and s.strip()]
                if not scopes or len(scopes) != len(raw_scopes):
                    return _json_response(
                        start_response,
                        400,
                        {"ok": False, "error": "scopes must be a non-empty list of non-empty strings"},
                    )

                has_expires_at = payload.get("expires_at") is not None
                has_ttl_seconds = payload.get("ttl_seconds") is not None
                if has_expires_at and has_ttl_seconds:
                    return _json_response(
                        start_response,
                        400,
                        {"ok": False, "error": "provide either expires_at or ttl_seconds, not both"},
                    )
                expires_at: datetime | None = None
                if has_expires_at:
                    raw_exp = payload.get("expires_at")
                    if not isinstance(raw_exp, str) or not raw_exp.strip():
                        return _json_response(
                            start_response,
                            400,
                            {"ok": False, "error": "expires_at must be an ISO-8601 string"},
                        )
                    try:
                        parsed = datetime.fromisoformat(raw_exp.strip())
                    except ValueError:
                        return _json_response(
                            start_response,
                            400,
                            {"ok": False, "error": "invalid expires_at ISO-8601 timestamp"},
                        )
                    expires_at = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
                elif has_ttl_seconds:
                    raw_ttl = payload.get("ttl_seconds")
                    if isinstance(raw_ttl, bool):
                        return _json_response(
                            start_response,
                            400,
                            {"ok": False, "error": "ttl_seconds must be a positive number"},
                        )
                    try:
                        ttl = float(raw_ttl)
                    except (TypeError, ValueError):
                        return _json_response(
                            start_response,
                            400,
                            {"ok": False, "error": "ttl_seconds must be a positive number"},
                        )
                    if ttl <= 0:
                        return _json_response(
                            start_response,
                            400,
                            {"ok": False, "error": "ttl_seconds must be positive"},
                        )
                    expires_at = datetime.now(tz=UTC) + timedelta(seconds=ttl)

                grant_kwargs: dict[str, Any] = {
                    "grantor": grantor,
                    "grantee": grantee,
                    "scopes": frozenset(scopes),
                    "expires_at": expires_at,
                }
                raw_grant_id = payload.get("grant_id")
                if raw_grant_id is not None:
                    grant_id = str(raw_grant_id).strip()
                    if grant_id:
                        grant_kwargs["grant_id"] = grant_id
                grant = DelegationGrant(**grant_kwargs)
                run_as_authority.grants.add(grant)
                return _json_response(
                    start_response,
                    201,
                    {"ok": True, "grant": _serialize_grant(grant)},
                )

            if method == "DELETE" and path.startswith("/api/v1/operator/run-as/grants/"):
                from nexus.connectors.run_as import run_as_authority

                grant_id = path.removeprefix("/api/v1/operator/run-as/grants/").strip()
                if not grant_id or "/" in grant_id:
                    return _json_response(
                        start_response, 400, {"ok": False, "error": "invalid grant_id"}
                    )
                revoked = run_as_authority.grants.revoke(grant_id)
                if revoked:
                    return _json_response(
                        start_response,
                        200,
                        {"ok": True, "grant_id": grant_id, "revoked": True},
                    )
                return _json_response(
                    start_response,
                    404,
                    {"ok": False, "error": "grant_not_found", "grant_id": grant_id},
                )

            if method == "POST" and path == "/api/v1/operator/workflows/continue":
                payload = _load_json_body(environ)
                result = asyncio.run(
                    router.continue_workflow(
                        workflow_id=str(payload.get("workflow_id") or "").strip() or None,
                        issue_number=str(payload.get("issue_number") or "").strip() or None,
                        target_agent=str(payload.get("target_agent") or "").strip() or None,
                    )
                )
                return _json_response(start_response, 200 if result.get("ok") else 400, result)

            if method == "POST" and path == "/api/v1/operator/workflows/retry-step":
                payload = _load_json_body(environ)
                target_agent = str(payload.get("target_agent") or "").strip()
                if not target_agent:
                    raise ValueError("target_agent is required for retry-step requests")
                result = asyncio.run(
                    router.retry_workflow_step(
                        workflow_id=str(payload.get("workflow_id") or "").strip() or None,
                        issue_number=str(payload.get("issue_number") or "").strip() or None,
                        target_agent=target_agent,
                    )
                )
                return _json_response(start_response, 200 if result.get("ok") else 400, result)

            if method == "POST" and path == "/api/v1/operator/workflows/cancel":
                payload = _load_json_body(environ)
                result = asyncio.run(
                    router.cancel_workflow(
                        workflow_id=str(payload.get("workflow_id") or "").strip() or None,
                        issue_number=str(payload.get("issue_number") or "").strip() or None,
                    )
                )
                return _json_response(start_response, 200 if result.get("ok") else 400, result)

            if method == "POST" and path == "/api/v1/operator/workflows/refresh-state":
                payload = _load_json_body(environ)
                result = asyncio.run(
                    router.refresh_workflow_state(
                        workflow_id=str(payload.get("workflow_id") or "").strip() or None,
                        issue_number=str(payload.get("issue_number") or "").strip() or None,
                    )
                )
                return _json_response(start_response, 200 if result.get("ok") else 400, result)

            if method == "POST" and path == "/api/v1/operator/doctor":
                payload = _load_json_body(environ)
                result = asyncio.run(
                    router.get_doctor(
                        workflow_id=str(payload.get("workflow_id") or "").strip() or None,
                        issue_number=str(payload.get("issue_number") or "").strip() or None,
                        project_key=str(payload.get("project_key") or "").strip() or None,
                        target=str(payload.get("target") or "").strip() or None,
                        apply_fix=bool(payload.get("fix")),
                    )
                )
                return _json_response(start_response, 200 if result.get("ok") else 400, result)

            if method == "POST" and path == "/api/v1/bridge/openclaw/reply":
                payload = _load_json_body(environ)
                _validate_reply_payload(payload)
                reply = ReplyRequest.from_dict(payload)
                _secret = str(config.reply_token_secret or config.auth_token or "").strip()
                validate_reply_token(
                    reply.reply_token,
                    secret=_secret,
                    correlation_id=str(reply.correlation_id or ""),
                    workflow_id=str(reply.workflow_id or ""),
                    session_id=str(reply.session_id or ""),
                    sender_id=str(reply.sender_id or ""),
                    action=str(reply.action or ""),
                )
                result = asyncio.run(router.receive_reply(reply))
                return _command_result_response(start_response, result)

            # ── nexus/agents/ multi-agent bridge endpoint ─────────────────────
            if method == "POST" and path == "/api/v1/agents/run":
                payload = _load_json_body(environ)
                from nexus.core.command_bridge.agents_handler import handle_agents_run

                result = asyncio.run(handle_agents_run(payload, config=config))
                status = 200 if result.get("ok") else 400
                return _json_response(start_response, status, result)

            # ── chat operator: Q&A grounded in live inventory ────────────────
            if method == "POST" and path == "/api/v1/chat":
                payload = _load_json_body(environ)
                from nexus.core.command_bridge.chat_handler import handle_chat_run

                result = asyncio.run(handle_chat_run(payload, config=config))
                status = 200 if result.get("ok") else 400
                return _json_response(start_response, status, result)

            if method == "GET" and path == "/chat":
                return _json_response(
                    start_response,
                    404,
                    {"error": "The chat page moved to Nexus Studio: run `nexus studio`", "error_code": "moved"},
                )

            if method == "GET" and path == "/api/v1/platform/inventory":
                from nexus.core.command_bridge.platform_handler import (
                    handle_platform_inventory,
                )

                result = asyncio.run(handle_platform_inventory({}, config=config))
                status = 200 if result.get("ok") else 400
                return _json_response(start_response, status, result)

            if method == "POST" and path == "/api/v1/n8n/runs":
                payload = _load_json_body(environ)
                from nexus.core.command_bridge.n8n_state_machine import create_run

                result = create_run(payload)
                return _json_response(start_response, 201, result)

            if method == "POST" and path == "/api/v1/n8n/intake":
                payload = _load_json_body(environ)
                from nexus.core.command_bridge.n8n_intake import create_intake_task

                result = asyncio.run(create_intake_task(payload))
                return _json_response(start_response, 202 if result.get("ok") else 400, result)

            if method == "POST" and path == "/api/v1/n8n/runs/update":
                payload = _load_json_body(environ)
                from nexus.core.command_bridge.n8n_state_machine import update_run

                result = update_run(payload)
                return _json_response(start_response, 200, result)

            if method == "GET" and path.startswith("/api/v1/n8n/runs/"):
                run_id = path.rsplit("/", 1)[-1]
                from nexus.core.command_bridge.n8n_state_machine import get_run

                result = get_run(run_id)
                return _json_response(start_response, 200, result)

            if method == "POST" and path == "/api/v1/n8n/coding/execute":
                payload = _load_json_body(environ)
                from nexus.core.command_bridge.n8n_state_machine import execute_coding_task

                result = execute_coding_task(payload)
                return _json_response(start_response, 202, result)

            return _json_response(start_response, 404, {"error": "Not found"})
        except ReplyTokenError as exc:
            error_code = getattr(exc, "code", "invalid_reply_token")
            status_code = (
                410 if error_code in {"reply_token_expired", "reply_replay_detected"} else 409
            )
            return _json_response(
                start_response, status_code, {"error": str(exc), "error_code": error_code}
            )
        except ValueError as exc:
            return _json_response(
                start_response, 400, {"error": str(exc), "error_code": "invalid_request"}
            )
        except Exception:
            _logger.exception("Unexpected error in command bridge request handler")
            return _json_response(
                start_response,
                500,
                {"error": "Internal server error", "error_code": "internal_error"},
            )

    return _app


def run_command_bridge_server(
    router: CommandRouter,
    *,
    config: CommandBridgeConfig,
) -> None:
    """Run the command bridge using the stdlib WSGI server."""

    app = create_command_bridge_app(router, config=config)
    if not config.require_tls and config.host not in ("127.0.0.1", "::1", "localhost"):
        _logger.warning(
            "Nexus command bridge is listening on %s without TLS enforcement. "
            "Set require_tls=True and place a TLS-terminating proxy in front of the bridge.",
            config.host,
        )
    with make_server(config.host, int(config.port), app) as server:
        _logger.info("Nexus command bridge listening on http://%s:%s", config.host, config.port)
        server.serve_forever()


def _check_tls(
    environ: dict[str, Any], *, config: CommandBridgeConfig
) -> tuple[int, str, str] | None:
    if not config.require_tls:
        return None
    proto = str(environ.get("HTTP_X_FORWARDED_PROTO") or "").strip().lower()
    if proto != "https":
        return (
            403,
            "TLS is required: ensure a TLS-terminating proxy sets X-Forwarded-Proto: https",
            "tls_required",
        )
    return None


def _authorize_request(
    environ: dict[str, Any], *, config: CommandBridgeConfig
) -> tuple[int, str, str] | None:
    expected = str(config.auth_token or "").strip()
    if not expected:
        return 503, "Command bridge auth token is not configured", "auth_token_not_configured"
    header = str(environ.get("HTTP_AUTHORIZATION", "") or "").strip()
    if not header.startswith("Bearer "):
        return 401, "Missing bearer token", "missing_bearer_token"
    token = header.partition("Bearer ")[2].strip()
    if token != expected:
        return 401, "Invalid bearer token", "invalid_bearer_token"
    if config.replay_protection_enabled:
        return _check_replay_protection(environ, config=config)
    return None


def _check_replay_protection(
    environ: dict[str, Any], *, config: CommandBridgeConfig
) -> tuple[int, str, str] | None:
    window = int(config.replay_window_seconds or _DEFAULT_REPLAY_WINDOW)
    raw_ts = str(environ.get("HTTP_X_NEXUS_TIMESTAMP") or "").strip()
    if not raw_ts:
        return 401, "Missing X-Nexus-Timestamp header", "missing_timestamp"
    try:
        req_ts = float(raw_ts)
    except ValueError:
        return 401, "Invalid X-Nexus-Timestamp value", "invalid_timestamp"
    skew = abs(time.time() - req_ts)
    if skew > window:
        return 401, "Request timestamp is outside the acceptable window", "timestamp_out_of_window"
    nonce = str(environ.get("HTTP_X_NEXUS_NONCE") or "").strip()
    if not nonce:
        return 401, "Missing X-Nexus-Nonce header", "missing_nonce"
    # Nonces are kept until req_ts + window so that every replay within the
    # acceptance window is caught regardless of when it arrives.
    expiry = req_ts + window
    if not _NONCE_CACHE.check_and_add(nonce, expiry):
        return 401, "Request nonce has already been used (replay detected)", "replay_detected"
    return None


def _validate_requester(
    request: CommandRequest, *, config: CommandBridgeConfig
) -> tuple[str, str] | None:
    requester = request.requester
    sender_id = str(requester.sender_id or "").strip()
    allowed_sender_ids = [
        str(item or "").strip()
        for item in (config.allowed_sender_ids or [])
        if str(item or "").strip()
    ]

    # Backward-compatible auth gate:
    # if requester auth marker is missing, still allow explicitly allowlisted senders.
    if config.require_authorized_sender and requester.is_authorized_sender is not True:
        if not (allowed_sender_ids and sender_id in allowed_sender_ids):
            return "Authenticated OpenClaw requester is required", "requester_not_authorized"

    allowed_sources = [
        str(item or "").strip().lower()
        for item in (config.allowed_sources or [])
        if str(item or "").strip()
    ]
    if allowed_sources:
        source = str(requester.source_platform or "").strip().lower()
        if source not in allowed_sources:
            return f"Source '{requester.source_platform}' is not allowed", "source_not_allowed"

    if allowed_sender_ids and sender_id not in allowed_sender_ids:
        return f"Sender '{sender_id}' is not allowed", "sender_not_allowed"
    return None


def _serialize_grant(grant: Any) -> dict[str, Any]:
    return {
        "grant_id": grant.grant_id,
        "grantor": grant.grantor,
        "grantee": grant.grantee,
        "scopes": sorted(grant.scopes),
        "expires_at": grant.expires_at.isoformat() if grant.expires_at else None,
        "active": grant.is_active(datetime.now(tz=UTC)),
    }


def _linkedin_publish_principal(environ: dict[str, Any], nexus_id: str | None) -> str | None:
    """Resolve the caller's canonical nexus_id when publishing for an explicit account.

    Only applies when the body names ``nexus_id`` *and* the request carries an
    authenticated sender header. Returns ``None`` (self-service) otherwise, or
    when the sender has no linked Nexus session.
    """
    if not nexus_id:
        return None
    sender = str(
        environ.get("HTTP_X_SENDER_ID") or environ.get("HTTP_X_OPENCLAW_SENDER_ID") or ""
    ).strip()
    platform = str(
        environ.get("HTTP_X_SENDER_PLATFORM") or environ.get("HTTP_X_OPENCLAW_PLATFORM") or ""
    ).strip()
    if not sender or not platform:
        return None
    try:
        from nexus.core.social_publish_linkedin import _get_latest_auth_session_for_chat

        session = _get_latest_auth_session_for_chat(platform, sender)
    except Exception:
        _logger.warning("run-as principal lookup failed", exc_info=True)
        return None
    principal = str(getattr(session, "nexus_id", "") or "").strip() if session else ""
    return principal or None


def _query_params(environ: dict[str, Any]) -> dict[str, list[str]]:
    raw = str(environ.get("QUERY_STRING", "") or "")
    return parse_qs(raw, keep_blank_values=False)


def _str_param(params: dict[str, list[str]], name: str) -> str | None:
    values = params.get(name) or []
    if not values:
        return None
    value = str(values[0] or "").strip()
    return value or None


def _int_param(params: dict[str, list[str]], name: str, default: int) -> int:
    raw = _str_param(params, name)
    if raw is None:
        return int(default)
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Query parameter '{name}' must be an integer") from exc


def _bool_param(params: dict[str, list[str]], name: str) -> bool:
    raw = _str_param(params, name)
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _validate_reply_payload(payload: dict[str, Any]) -> None:
    """Raise ValueError if the reply payload fails basic schema validation."""
    if not isinstance(payload, dict):
        raise ValueError("Reply payload must be a JSON object")
    correlation_id = str(payload.get("correlation_id") or "").strip()
    if not correlation_id:
        raise ValueError("Reply payload must include a non-empty 'correlation_id'")
    content = payload.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("Reply payload 'content' must be a string")
    sender_id = payload.get("sender_id")
    if sender_id is not None and not isinstance(sender_id, str):
        raise ValueError("Reply payload 'sender_id' must be a string")
    reply_token = str(payload.get("reply_token") or "").strip()
    if not reply_token:
        raise ValueError("Reply payload must include a non-empty 'reply_token'")


def _load_json_body(environ: dict[str, Any]) -> dict[str, Any]:
    length_header = str(environ.get("CONTENT_LENGTH", "") or "").strip()
    try:
        length = int(length_header) if length_header else 0
    except ValueError as exc:
        raise ValueError("Invalid Content-Length header") from exc
    body = environ["wsgi.input"].read(length) if length > 0 else b"{}"
    if not body:
        return {}
    try:
        payload = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise ValueError("JSON body must be an object")
    return payload


def _command_result_response(start_response, result: CommandResult):
    status_code = 202 if result.status == "accepted" else 200
    return _json_response(start_response, status_code, result.to_dict())


def _maybe_dispatch_route_feedback_prompt_external(
    *, router: CommandRouter, request: CommandRequest, result: CommandResult
) -> None:
    """Best-effort fallback: send router feedback card directly from /commands/route.

    This removes hard dependency on a second /router/feedback-card callback from OpenClaw.
    """
    try:
        telegram_user_id = str(getattr(request.requester, "sender_id", "") or "").strip()
        if not telegram_user_id:
            return

        result_data = dict(getattr(result, "data", {}) or {})
        if not isinstance(result_data.get("routing_feedback"), dict):
            return

        source_message_id = None
        metadata = getattr(request.context, "metadata", {}) if request.context is not None else {}
        if isinstance(metadata, dict):
            source_message_id = (
                str(
                    metadata.get("source_message_id")
                    or metadata.get("message_id")
                    or metadata.get("telegram_message_id")
                    or ""
                ).strip()
                or None
            )

        source_channel = (
            str(getattr(request.requester, "source_platform", "") or "openclaw").strip()
            or "openclaw"
        )

        sent = asyncio.run(
            maybe_send_feedback_prompt_external(
                telegram_user_id=telegram_user_id,
                feedback_config=getattr(router.hands_free_deps, "router_feedback_config", None),
                result=result_data,
                source_message_id=source_message_id,
                source_channel=source_channel,
            )
        )
        if sent:
            _logger.info(
                "Router feedback prompt sent from /commands/route fallback for telegram_user_id=%s",
                telegram_user_id,
            )
        else:
            _logger.debug(
                "Router feedback prompt not sent from /commands/route fallback for telegram_user_id=%s",
                telegram_user_id,
            )
    except Exception:
        _logger.warning("/commands/route feedback fallback failed", exc_info=True)


def _json_response(start_response, status_code: int, payload: dict[str, Any]):
    body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    start_response(
        f"{status_code} {_status_text(status_code)}",
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


def _status_text(status_code: int) -> str:
    mapping = {
        200: "OK",
        202: "Accepted",
        400: "Bad Request",
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        500: "Internal Server Error",
        503: "Service Unavailable",
    }
    return mapping.get(status_code, "OK")
