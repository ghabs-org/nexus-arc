"""API tokens for shared Studio: scripts and agents call the API as the member who made them.

A token acts for the member who created it, with a role no higher than theirs. It
stops working when it expires, is revoked, or that member loses their binding or
Nexus project access. Only the secret's SHA-256 is stored; the token is shown once.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta

from nexus.core.studio_team import ROLES, TeamAccessError

TOKEN = re.compile(r"nxs_([0-9a-f]{12})_([A-Za-z0-9_-]{43})")


def _digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


class StudioApiTokens:
    def __init__(self, studio):
        self.studio = studio

    def _path(self, identity):
        return self.studio._path("api-tokens", identity)

    def _owner(self, actor):
        if not self.studio.team:
            raise ValueError(
                "API tokens are for shared Studio; desktop Studio trusts local callers"
            )
        if not actor or actor.get("role") != "owner" or actor.get("token_id"):
            raise TeamAccessError("Only an owner signed in through Nexus can manage API tokens")

    @staticmethod
    def _public(record):
        return {key: value for key, value in record.items() if key != "secret_sha256"}

    def list(self, actor):
        if not self.studio.team:
            return {"enabled": False, "items": []}
        self._owner(actor)
        items = [self._public(r) for r in self.studio.records("api-tokens", limit=None)]
        items.sort(key=lambda r: r["created_at"], reverse=True)
        return {"enabled": True, "items": items, "roles": list(ROLES)}

    def create(self, payload, actor):
        self._owner(actor)
        name = str(payload.get("name") or "").strip()
        if not 1 <= len(name) <= 80:
            raise ValueError("Name the token in up to 80 characters")
        if payload.get("role") not in ROLES:
            raise ValueError("Choose the viewer, operator, builder or owner role")
        days = payload.get("expires_days", 90)
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("A token expires after 1 to 365 days")
        identity, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        record = {
            "id": identity,
            "name": name,
            "role": payload["role"],
            "created_by": actor["nexus_id"],
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(days=days)).isoformat(),
            "revoked_at": None,
            "last_used_at": None,
            "secret_sha256": _digest(secret),
        }
        self.studio._write(self._path(identity), record)
        return {**self._public(record), "token": f"nxs_{identity}_{secret}"}

    def revoke(self, identity, actor):
        self._owner(actor)
        path = self._path(identity)
        if not re.fullmatch(r"[0-9a-f]{12}", identity) or not path.exists():
            raise ValueError("Unknown API token")
        record = self.studio._read(path)
        record["revoked_at"] = record["revoked_at"] or datetime.now(UTC).isoformat()
        self.studio._write(path, record)
        return self._public(record)

    def principal(self, authorization):
        """The acting member for a valid `Bearer nxs_…` header, else None."""
        team = self.studio.team
        scheme, _, value = (authorization or "").partition(" ")
        match = TOKEN.fullmatch(value.strip()) if team and scheme.lower() == "bearer" else None
        if not match:
            return None
        identity, secret = match.groups()
        path = self._path(identity)
        if not path.exists():
            return None
        record = self.studio._read(path)
        now = datetime.now(UTC)
        if (
            record.get("revoked_at")
            or datetime.fromisoformat(record["expires_at"]) <= now
            or not hmac.compare_digest(record["secret_sha256"], _digest(secret))
        ):
            return None
        member = record["created_by"]
        bound = team.bindings.get(member)
        try:
            if not bound or not team.manager.has_project_access(member, team.project_key):
                return None
        except Exception:
            return None
        last = record.get("last_used_at")
        if not last or now - datetime.fromisoformat(last) > timedelta(minutes=1):
            record["last_used_at"] = now.isoformat()
            self.studio._write(path, record)
        return {
            "nexus_id": member,
            "role": min(record["role"], bound, key=ROLES.__getitem__),
            "session_id": f"token-{identity}",
            "token_id": identity,
        }
