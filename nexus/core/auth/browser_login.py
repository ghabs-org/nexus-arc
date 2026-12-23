"""Browser-initiated identity login using the existing Nexus account store.

Git providers establish project identity. Social identities must be linked from
an existing Git-backed account; their tokens never establish project membership.
The encrypted, short-lived context binds callbacks to the initiating browser;
the database's existing one-time OAuth state and expiry checks still apply.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from nexus.core.auth import oauth_onboarding_domain as onboarding
from nexus.core.auth import social_apps
from nexus.core.auth.credential_crypto import decrypt_secret, encrypt_secret

COOKIE_NAME = "nexus_browser_login"
TTL_SECONDS = 900
# Preserve Origin on same-site form POSTs while hiding external referrers.
# A no-referrer document policy makes native browser forms send Origin: null.
FORM_REFERRER_POLICY = "same-origin"
PROVIDERS = {"github": "GitHub", "gitlab": "GitLab", "linkedin": "LinkedIn", "x": "X", "meta": "Meta"}


def _normalized_origin(value: str, *, header: bool = False) -> tuple[str, str, int] | None:
    """Normalize HTTP origins without trusting proxy headers or URL credentials."""
    try:
        if not value or any(ord(char) <= 32 or ord(char) == 127 for char in value):
            return None
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or (header and (parsed.path or parsed.query or parsed.fragment))):
            return None
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if port <= 0:
            return None
        return parsed.scheme, parsed.hostname.lower(), port
    except ValueError:
        return None


def browser_callback_origin(provider: str) -> tuple[str, str, int]:
    """Use the same trusted callback configuration as the selected OAuth flow."""
    if provider not in PROVIDERS:
        raise ValueError("Choose a configured Nexus identity provider.")
    origin = _normalized_origin(onboarding._oauth_callback_url(provider))
    if origin is None:
        raise ValueError("The public sign-in callback address is not configured correctly.")
    return origin


def browser_login_origin_allowed(*, provider: str, origin: str | None, fetch_site: str | None) -> bool:
    expected = browser_callback_origin(provider)
    if fetch_site == "cross-site":
        return False
    return origin is None or _normalized_origin(origin, header=True) == expected


def browser_cookie_requires_https(host: str) -> bool:
    """Retain Secure on later requests proxied to HTTP from a configured HTTPS site."""
    requested = _normalized_origin("https://" + host, header=True)
    if requested is None:
        return False
    for provider in PROVIDERS:
        try:
            if browser_callback_origin(provider) == requested:
                return True
        except ValueError:
            continue
    return False


def provider_client_id(provider: str) -> str:
    if provider in social_apps.PREFIXES:
        return social_apps.credentials(provider)[0]
    return os.getenv(f"NEXUS_{provider.upper()}_CLIENT_ID", "").strip()


def configured_identity_providers() -> list[dict[str, str]]:
    """Return configured identity providers without exposing client credentials."""
    def ready(provider):
        if provider in social_apps.PREFIXES:
            return social_apps.configured(provider)
        return provider_client_id(provider) and os.getenv(f"NEXUS_{provider.upper()}_CLIENT_SECRET", "").strip()

    return [{"id": provider, "label": label} for provider, label in PROVIDERS.items() if ready(provider)]


def safe_return_path(value: str | None, default: str = "/") -> str:
    """Accept only local paths, including after percent decoding."""
    candidate = str(value or "").strip()
    decoded = candidate
    for _ in range(3):
        decoded = unquote(decoded)
    if (not candidate.startswith("/") or decoded.startswith("//")
            or "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
            or urlsplit(decoded).netloc):
        return default
    return candidate


def start_browser_login(*, provider: str, next_path: str = "/") -> dict[str, str | int]:
    """Create a fresh anonymous auth attempt, never reuse a supplied session."""
    return _start_attempt(provider=provider, next_path=next_path, nexus_id=str(uuid4()), intent="login")


def connection_owner(session_id: str) -> str:
    """Connect from a verified browser account using a separate protected attempt."""
    record = onboarding.get_auth_session(onboarding.resolve_login_session_id(session_id))
    if (not record or record.chat_platform not in {"web-login", "web-connect"}
            or record.status not in {"oauth_done", "completed"}
            or record.expires_at <= onboarding._now_utc()):
        raise ValueError("Sign in before connecting another account.")
    credentials = onboarding.get_user_credentials(record.nexus_id)
    if not credentials or not (credentials.github_user_id or credentials.gitlab_user_id):
        raise ValueError("A Git identity is required before connecting another account.")
    return record.nexus_id


def start_browser_connection(*, session_id: str, provider: str, next_path: str) -> dict[str, str | int]:
    return _start_attempt(provider=provider, next_path=next_path, nexus_id=connection_owner(session_id), intent="connect")


def start_studio_linkedin_connection(session_id: str, *, organization_consent: bool, member_consent: bool = False) -> dict[str, str | int]:
    return _start_attempt(provider="linkedin", next_path="/#connectors", nexus_id=connection_owner(session_id),
                          intent="connect", organization_consent=organization_consent, member_consent=member_consent)


def _start_attempt(*, provider: str, next_path: str, nexus_id: str, intent: str,
                   organization_consent: bool | None = None, member_consent: bool = False) -> dict[str, str | int]:
    if provider not in {item["id"] for item in configured_identity_providers()}:
        raise ValueError("This identity provider is not configured.")
    session_id = onboarding.create_login_session_for_user(
        nexus_id=nexus_id, discord_user_id="", discord_username=None,
        chat_platform=f"web-{intent}",
    )
    try:
        if organization_consent is not None:
            if provider != "linkedin" or intent != "connect":
                raise ValueError("Invalid organization connection")
            url, state = onboarding.start_linkedin_oauth(
                session_id, organization_consent=organization_consent, member_consent=member_consent,
                profile_only=not (organization_consent or member_consent),
            )
        else:
            url, state = onboarding.start_oauth_flow(session_id, provider=provider)
        payload = json.dumps({
            "purpose": "nexus-browser-login-v1", "session_id": session_id,
            "provider": provider, "state": state, "intent": intent, "member_consent": member_consent,
            "next": safe_return_path(next_path), "expires": time.time() + TTL_SECONDS,
        })
        context = base64.urlsafe_b64encode(encrypt_secret(payload).encode()).decode()
    except Exception:
        onboarding.update_auth_session(session_id=session_id, status="expired", oauth_state_hash="")
        raise
    return {"authorization_url": url, "context": context, "max_age": TTL_SECONDS}


def validate_browser_callback(*, context: str, provider: str, state: str) -> dict:
    """Reject foreign browsers, tampering, stale attempts and provider mixups."""
    try:
        if not context or len(context) > 4096 or not state:
            raise ValueError
        payload = json.loads(decrypt_secret(base64.urlsafe_b64decode(context).decode()))
        if (payload["purpose"] != "nexus-browser-login-v1"
                or payload["provider"] != provider or provider not in PROVIDERS
                or float(payload["expires"]) <= time.time()
                or not secrets.compare_digest(str(payload["state"]), state)):
            raise ValueError
        record = onboarding._assert_valid_callback_session(state, provider)
        if (payload["intent"] not in {"login", "connect"}
                or record.chat_platform != f"web-{payload['intent']}"
                or record.session_id != payload["session_id"]):
            raise ValueError
    except Exception as exc:
        raise ValueError("Sign-in expired or belongs to another browser. Please start again.") from exc
    payload["next"] = safe_return_path(payload.get("next"))
    return payload


def complete_browser_login(*, context: str, provider: str, state: str, code: str) -> dict:
    """Reuse verified Git identity resolution, encrypted credentials and ACL sync."""
    payload = validate_browser_callback(context=context, provider=provider, state=state)
    if not str(code or "").strip():
        raise ValueError("Missing authorization code.")
    complete = {
        "github": onboarding.complete_github_oauth, "gitlab": onboarding.complete_gitlab_oauth,
        "linkedin": onboarding.complete_linkedin_oauth, "x": onboarding.complete_x_oauth,
        "meta": onboarding.complete_meta_oauth,
    }[provider]
    if provider == "linkedin" and payload["intent"] == "connect" and payload.get("member_consent"):
        result = onboarding.complete_linkedin_oauth(code=code, state=state, member_consent=True)
    else:
        result = complete(code=code, state=state)
    return {**result, "next": payload["next"], "intent": payload["intent"]}
