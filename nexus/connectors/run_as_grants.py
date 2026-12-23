"""Persistent run-as delegation grants (stdlib SQLite, no extra deps).

Location: ``NEXUS_RUN_AS_GRANTS_DB`` if set, else
``<NEXUS_STATE_DIR>/run_as_grants.sqlite``. If that path is not writable the
process falls back to an in-memory store and logs a warning. The fallback only
ever *loses* grants, so it fails towards denial, never towards access.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from nexus.connectors.run_as import DelegationGrant, InMemoryGrantStore, ManagedGrantStore

logger = logging.getLogger(__name__)

GRANTS_DB_ENV = "NEXUS_RUN_AS_GRANTS_DB"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_as_grants (
    grant_id   TEXT PRIMARY KEY,
    grantor    TEXT NOT NULL,
    grantee    TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_run_as_grants_pair ON run_as_grants (grantor, grantee);
"""


def _to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _row_to_grant(row: sqlite3.Row) -> DelegationGrant:
    return DelegationGrant(
        grantor=row["grantor"],
        grantee=row["grantee"],
        scopes=frozenset(json.loads(row["scopes"])),
        expires_at=datetime.fromisoformat(row["expires_at"]) if row["expires_at"] else None,
        grant_id=row["grant_id"],
    )


class SqliteGrantStore:
    """Thread-safe SQLite grant store. One connection per call keeps it simple."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection that commits, or rolls back on an error, and is then closed."""
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def add(self, grant: DelegationGrant) -> DelegationGrant:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO run_as_grants VALUES (?, ?, ?, ?, ?, ?)",
                (
                    grant.grant_id,
                    grant.grantor,
                    grant.grantee,
                    json.dumps(sorted(grant.scopes)),
                    _to_iso(grant.expires_at),
                    datetime.now(tz=UTC).isoformat(),
                ),
            )
        return grant

    def get(self, grant_id: str) -> DelegationGrant | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM run_as_grants WHERE grant_id = ?", (grant_id,)).fetchone()
        return _row_to_grant(row) if row else None

    def revoke(self, grant_id: str) -> bool:
        with self._lock, self._connect() as conn:
            return conn.execute("DELETE FROM run_as_grants WHERE grant_id = ?", (grant_id,)).rowcount > 0

    def list_for(self, *, grantor: str | None = None, grantee: str | None = None) -> list[DelegationGrant]:
        clauses, params = [], []
        if grantor is not None:
            clauses.append("grantor = ?")
            params.append(grantor)
        if grantee is not None:
            clauses.append("grantee = ?")
            params.append(grantee)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM run_as_grants{where} ORDER BY created_at", params).fetchall()
        return [_row_to_grant(r) for r in rows]

    def find(self, *, grantor: str, grantee: str) -> list[DelegationGrant]:
        return self.list_for(grantor=grantor, grantee=grantee)


def default_grants_path() -> Path:
    explicit = os.getenv(GRANTS_DB_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    from nexus.core.config.paths import load_path_config_from_env

    return Path(load_path_config_from_env()["NEXUS_STATE_DIR"]) / "run_as_grants.sqlite"


_default_lock = threading.Lock()
_default_store: ManagedGrantStore | None = None


def default_grant_store() -> ManagedGrantStore:
    global _default_store
    with _default_lock:
        if _default_store is None:
            path = default_grants_path()
            try:
                _default_store = SqliteGrantStore(path)
            except (OSError, sqlite3.Error) as exc:
                logger.warning(
                    "run-as grant store at %s unavailable (%s); using in-memory grants", path, exc
                )
                _default_store = InMemoryGrantStore()
        return _default_store


def reset_default_grant_store() -> None:
    """Testing hook: forget the cached process-wide store."""
    global _default_store
    with _default_lock:
        _default_store = None


__all__ = [
    "GRANTS_DB_ENV",
    "SqliteGrantStore",
    "default_grant_store",
    "default_grants_path",
    "reset_default_grant_store",
]
