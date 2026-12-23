"""Run-as authority for credentialed connector actions.

Every connector call that resolves stored credentials should say *who* is
asking (the principal) and *whose* credentials it wants to use (acting_for).

Rules enforced by :class:`RunAsAuthority`:

1. The required scope (``<connector>.<action>``) must match one of the
   context's scopes. Patterns use ``fnmatch`` (``linkedin.*``, ``*``).
2. When ``principal_id == acting_for`` the scope check is sufficient.
3. When they differ, an active :class:`DelegationGrant` issued by
   ``acting_for`` to ``principal_id`` must also cover the scope.

Every decision (allow or deny) is emitted as a secret-free audit record to
the configured sinks and to the ``nexus.connectors.run_as`` logger.

Rollout mode comes from ``NEXUS_RUN_AS_MODE``:

- ``audit`` (default): denials are recorded but the call proceeds.
- ``enforce``: denials raise :class:`RunAsDenied`.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import Any, Literal, Protocol

logger = logging.getLogger(__name__)

from nexus.core.trace_context import current_trace_id  # noqa: E402

ActorKind = Literal["user", "agent", "workflow", "operator"]
RunAsMode = Literal["audit", "enforce"]
RUN_AS_MODE_ENV = "NEXUS_RUN_AS_MODE"


def resolve_mode(value: str | None = None) -> RunAsMode:
    raw = str(value if value is not None else os.getenv(RUN_AS_MODE_ENV, "audit")).strip().lower()
    return "enforce" if raw == "enforce" else "audit"


class RunAsDenied(PermissionError):  # noqa: N818
    """Raised when a run-as context is not allowed to perform an action."""

    def __init__(self, decision: RunAsDecision):
        super().__init__(decision.reason)
        self.decision = decision


@dataclass(frozen=True)
class RunAsContext:
    """Identity envelope for one connector call."""

    principal_id: str
    acting_for: str
    actor_kind: ActorKind = "user"
    scopes: frozenset[str] = field(default_factory=frozenset)
    workflow_id: str | None = None
    trace_id: str | None = None

    def __post_init__(self) -> None:
        if not str(self.principal_id or "").strip():
            raise ValueError("principal_id is required")
        if not str(self.acting_for or "").strip():
            raise ValueError("acting_for is required")
        object.__setattr__(self, "scopes", frozenset(self.scopes))

    @classmethod
    def self_service(cls, nexus_id: str, scopes: Iterable[str], **kwargs: Any) -> RunAsContext:
        """Context for a user acting on their own credentials."""
        return cls(principal_id=nexus_id, acting_for=nexus_id, scopes=frozenset(scopes), **kwargs)

    @property
    def is_delegated(self) -> bool:
        return self.principal_id != self.acting_for


@dataclass(frozen=True)
class DelegationGrant:
    """Permission from ``grantor`` letting ``grantee`` use its credentials."""

    grantor: str
    grantee: str
    scopes: frozenset[str]
    expires_at: datetime | None = None
    grant_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        object.__setattr__(self, "scopes", frozenset(self.scopes))

    def is_active(self, now: datetime) -> bool:
        if self.expires_at is None:
            return True
        expiry = self.expires_at if self.expires_at.tzinfo else self.expires_at.replace(tzinfo=UTC)
        return expiry > now

    def covers(self, scope: str) -> bool:
        return scope_matches(self.scopes, scope)


class GrantStore(Protocol):
    def find(self, *, grantor: str, grantee: str) -> Iterable[DelegationGrant]: ...


class ManagedGrantStore(GrantStore, Protocol):
    def add(self, grant: DelegationGrant) -> DelegationGrant: ...

    def get(self, grant_id: str) -> DelegationGrant | None: ...

    def revoke(self, grant_id: str) -> bool: ...

    def list_for(self, *, grantor: str | None = None, grantee: str | None = None) -> list[DelegationGrant]: ...


class InMemoryGrantStore:
    """Thread-safe in-process grant store. Swap for a persistent store later."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[str, DelegationGrant] = {}

    def add(self, grant: DelegationGrant) -> DelegationGrant:
        with self._lock:
            self._grants[grant.grant_id] = grant
        return grant

    def revoke(self, grant_id: str) -> bool:
        with self._lock:
            return self._grants.pop(grant_id, None) is not None

    def find(self, *, grantor: str, grantee: str) -> list[DelegationGrant]:
        return self.list_for(grantor=grantor, grantee=grantee)

    def get(self, grant_id: str) -> DelegationGrant | None:
        with self._lock:
            return self._grants.get(grant_id)

    def list_for(self, *, grantor: str | None = None, grantee: str | None = None) -> list[DelegationGrant]:
        with self._lock:
            return [
                g
                for g in self._grants.values()
                if (grantor is None or g.grantor == grantor) and (grantee is None or g.grantee == grantee)
            ]


@dataclass(frozen=True)
class RunAsDecision:
    allowed: bool
    reason: str
    scope: str
    context: RunAsContext
    grant_id: str | None = None
    mode: RunAsMode = "enforce"
    decided_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def audit_record(self) -> dict[str, Any]:
        """Secret-free record suitable for logs, issue comments or OTel attributes."""
        ctx = self.context
        return {
            "event": "connector.run_as",
            "allowed": self.allowed,
            "reason": self.reason,
            "scope": self.scope,
            "principal_id": ctx.principal_id,
            "acting_for": ctx.acting_for,
            "actor_kind": ctx.actor_kind,
            "delegated": ctx.is_delegated,
            "grant_id": self.grant_id,
            "mode": self.mode,
            "workflow_id": ctx.workflow_id,
            "trace_id": ctx.trace_id or current_trace_id(),
            "decided_at": self.decided_at.isoformat(),
        }


AuditSink = Callable[[dict[str, Any]], None]


def scope_matches(patterns: Iterable[str], scope: str) -> bool:
    return any(fnmatchcase(scope, p) for p in patterns)


class RunAsAuthority:
    """Authorize connector actions against a :class:`RunAsContext`."""

    def __init__(
        self,
        grants: GrantStore | None = None,
        sinks: Iterable[AuditSink] = (),
        mode: RunAsMode | None = None,
    ):
        self._grants = grants
        self._sinks: list[AuditSink] = list(sinks)
        self._mode = mode

    @property
    def grants(self) -> GrantStore:
        """Explicit store, else the process-wide persistent store (created lazily)."""
        if self._grants is None:
            from nexus.connectors.run_as_grants import default_grant_store

            self._grants = default_grant_store()
        return self._grants

    @property
    def mode(self) -> RunAsMode:
        """Explicit mode, else ``NEXUS_RUN_AS_MODE`` read at call time."""
        return self._mode or resolve_mode()

    def add_sink(self, sink: AuditSink) -> None:
        self._sinks.append(sink)

    def decide(self, context: RunAsContext, *, connector: str, action: str) -> RunAsDecision:
        scope = f"{connector}.{action}"
        if not scope_matches(context.scopes, scope):
            return RunAsDecision(False, f"scope '{scope}' not granted to principal", scope, context)
        if not context.is_delegated:
            return RunAsDecision(True, "self", scope, context)

        now = datetime.now(tz=UTC)
        for grant in self.grants.find(grantor=context.acting_for, grantee=context.principal_id):
            if grant.is_active(now) and grant.covers(scope):
                return RunAsDecision(True, "delegation", scope, context, grant_id=grant.grant_id)
        return RunAsDecision(
            False,
            f"no active delegation from '{context.acting_for}' to '{context.principal_id}' for '{scope}'",
            scope,
            context,
        )

    def authorize(self, context: RunAsContext, *, connector: str, action: str) -> RunAsDecision:
        """Decide, audit, and raise :class:`RunAsDenied` on denial in enforce mode."""
        decision = replace(self.decide(context, connector=connector, action=action), mode=self.mode)
        self._emit(decision)
        if not decision.allowed and decision.mode == "enforce":
            raise RunAsDenied(decision)
        return decision

    def _emit(self, decision: RunAsDecision) -> None:
        record = decision.audit_record()
        if not decision.allowed:
            logger.warning("connector.run_as denied (%s): %s", decision.mode, decision.reason)
        logger.info("connector.run_as", extra={"run_as": record})
        for sink in self._sinks:
            try:
                sink(record)
            except Exception:  # audit sinks must never break the call path
                logger.exception("run-as audit sink failed")


run_as_authority = RunAsAuthority()

__all__ = [
    "ActorKind",
    "AuditSink",
    "DelegationGrant",
    "GrantStore",
    "InMemoryGrantStore",
    "ManagedGrantStore",
    "RunAsAuthority",
    "RunAsContext",
    "RunAsDecision",
    "RunAsDenied",
    "RunAsMode",
    "RUN_AS_MODE_ENV",
    "resolve_mode",
    "run_as_authority",
    "scope_matches",
]
