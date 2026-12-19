"""LinkedIn connector primitives built on stored Nexus credentials.

This module provides a small reusable client/service layer that can be used by
OAuth onboarding, social publishing, and future connector operations without
re-implementing token/header/profile logic in multiple places.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import requests

from nexus.connectors.run_as import RunAsAuthority, RunAsContext, run_as_authority
from nexus.core.trace_context import inject_headers

CONNECTOR_NAME = "linkedin"

LINKEDIN_API_BASE = "https://api.linkedin.com/v2"
LINKEDIN_OPENID_USERINFO_URL = f"{LINKEDIN_API_BASE}/userinfo"
LINKEDIN_UGC_POSTS_URL = f"{LINKEDIN_API_BASE}/ugcPosts"


def _get_user_credentials(nexus_id: str):
    from nexus.core.auth.credential_store import get_user_credentials

    return get_user_credentials(str(nexus_id))


def _decrypt_secret(envelope: str) -> str:
    from nexus.core.auth.credential_crypto import decrypt_secret

    return decrypt_secret(envelope)


class LinkedInConnectorError(RuntimeError):
    """Raised when LinkedIn credential resolution or API calls fail."""


@dataclass(frozen=True)
class LinkedInConnection:
    """Resolved LinkedIn connection details for a Nexus user."""

    nexus_id: str
    access_token: str
    author_urn: str
    expires_at: datetime | None
    connected: bool
    member_publish_name: str | None = None

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        expiry = self.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        return expiry <= datetime.now(tz=UTC)


@dataclass(frozen=True)
class LinkedInAuthStatus:
    nexus_id: str
    connected: bool
    has_access_token: bool
    has_author_urn: bool
    author_urn: str | None
    expires_at: datetime | None
    is_expired: bool
    member_publish_name: str | None = None


class LinkedInClient:
    """Thin LinkedIn API client for a single resolved credential set."""

    def __init__(self, access_token: str, *, author_urn: str | None = None):
        token = str(access_token or "").strip()
        if not token:
            raise ValueError("access_token is required")
        self._access_token = token
        self._author_urn = str(author_urn or "").strip() or None

    @property
    def author_urn(self) -> str | None:
        return self._author_urn

    def build_headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        inject_headers(headers)
        return headers

    def get_userinfo(self, *, timeout: int = 10) -> dict[str, Any]:
        response = requests.get(
            LINKEDIN_OPENID_USERINFO_URL,
            headers=inject_headers({"Authorization": f"Bearer {self._access_token}"}),
            timeout=timeout,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise LinkedInConnectorError("LinkedIn userinfo response was not a JSON object.")
        return data

    def get_profile_me(self, *, timeout: int = 10) -> dict[str, Any]:
        profile = dict(self.get_userinfo(timeout=timeout))
        sub = str(profile.get("sub") or "").strip()
        if sub and not profile.get("author_urn"):
            profile["author_urn"] = f"urn:li:person:{sub}"
        elif self._author_urn and not profile.get("author_urn"):
            profile["author_urn"] = self._author_urn
        return profile


def member_target(account: LinkedInConnection | LinkedInAuthStatus) -> dict[str, str] | None:
    """Only explicit member consent establishes a personal publishing destination."""
    name = getattr(account, "member_publish_name", None)
    if (name and account.connected and not account.is_expired
            and (account.author_urn or "").startswith("urn:li:person:")
            and account.author_urn.removeprefix("urn:li:person:")):
        return {"kind": "member", "name": name, "urn": account.author_urn}
    return None


class LinkedInConnectorService:
    """Resolve stored LinkedIn credentials into auth status and profile access.

    Pass ``run_as`` to enforce acting-user authority and emit an audit record.
    ``run_as=None`` keeps the legacy, unchecked behaviour for existing callers.
    """

    def __init__(self, authority: RunAsAuthority | None = None):
        self._authority = authority

    @property
    def authority(self) -> RunAsAuthority:
        return self._authority or run_as_authority

    def _check(self, run_as: RunAsContext | None, *, nexus_id: str, action: str) -> None:
        if run_as is None:
            return
        if run_as.acting_for != str(nexus_id):
            raise LinkedInConnectorError(
                f"run_as.acting_for={run_as.acting_for!r} does not match nexus_id={nexus_id!r}."
            )
        self.authority.authorize(run_as, connector=CONNECTOR_NAME, action=action)

    def get_auth_status(
        self, *, nexus_id: str, run_as: RunAsContext | None = None
    ) -> LinkedInAuthStatus:
        self._check(run_as, nexus_id=nexus_id, action="auth_status.read")
        record = _get_user_credentials(str(nexus_id))
        author_urn = str(getattr(record, "linkedin_author_urn", "") or "").strip() or None
        token_enc = str(getattr(record, "linkedin_token_enc", "") or "").strip()
        expires_at = getattr(record, "linkedin_token_expires_at", None) if record else None
        has_token = bool(token_enc)
        has_author = bool(author_urn)
        connected = has_token and has_author
        is_expired = False
        if expires_at is not None:
            expiry = expires_at
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            is_expired = expiry <= datetime.now(tz=UTC)
        return LinkedInAuthStatus(
            nexus_id=str(nexus_id),
            connected=connected,
            has_access_token=has_token,
            has_author_urn=has_author,
            member_publish_name=getattr(record, "linkedin_member_publish_name", None),
            author_urn=author_urn,
            expires_at=expires_at,
            is_expired=is_expired,
        )

    def get_connection(
        self, *, nexus_id: str, run_as: RunAsContext | None = None
    ) -> LinkedInConnection:
        self._check(run_as, nexus_id=nexus_id, action="connection.use")
        record = _get_user_credentials(str(nexus_id))
        if not record:
            raise LinkedInConnectorError(f"No credential record found for nexus_id={nexus_id}.")

        token_enc = str(record.linkedin_token_enc or "").strip()
        author_urn = str(record.linkedin_author_urn or "").strip()
        if not token_enc:
            raise LinkedInConnectorError("LinkedIn access token is missing.")
        if not author_urn:
            raise LinkedInConnectorError("LinkedIn author URN is missing.")

        try:
            access_token = _decrypt_secret(token_enc)
        except Exception as exc:  # pragma: no cover - defensive error wrapper
            raise LinkedInConnectorError("Unable to decrypt stored LinkedIn credentials.") from exc

        return LinkedInConnection(
            nexus_id=str(nexus_id),
            access_token=access_token,
            author_urn=author_urn,
            expires_at=record.linkedin_token_expires_at,
            connected=True,
            member_publish_name=getattr(record, "linkedin_member_publish_name", None),
        )

    def get_client(self, *, nexus_id: str, run_as: RunAsContext | None = None) -> LinkedInClient:
        connection = self.get_connection(nexus_id=nexus_id, run_as=run_as)
        return LinkedInClient(connection.access_token, author_urn=connection.author_urn)

    def get_profile_me(
        self, *, nexus_id: str, timeout: int = 10, run_as: RunAsContext | None = None
    ) -> dict[str, Any]:
        connection = self.get_connection(nexus_id=nexus_id, run_as=run_as)
        client = LinkedInClient(connection.access_token, author_urn=connection.author_urn)
        return client.get_profile_me(timeout=timeout)


linkedin_connector_service = LinkedInConnectorService()

__all__ = [
    "CONNECTOR_NAME",
    "LINKEDIN_API_BASE",
    "LINKEDIN_OPENID_USERINFO_URL",
    "LINKEDIN_UGC_POSTS_URL",
    "LinkedInAuthStatus",
    "LinkedInClient",
    "LinkedInConnection",
    "LinkedInConnectorError",
    "LinkedInConnectorService",
    "linkedin_connector_service",
]
