"""Per-agent persistent memory with capacity caps and an audit trail (stdlib SQLite)."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nexus.core.trace_context import current_trace_id

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_memory (
    agent_id   TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT,
    PRIMARY KEY (agent_id, key)
);
CREATE TABLE IF NOT EXISTS agent_memory_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   TEXT NOT NULL,
    key        TEXT NOT NULL,
    action     TEXT NOT NULL,
    actor      TEXT,
    size_bytes INTEGER NOT NULL,
    trace_id   TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_agent_memory_audit_agent ON agent_memory_audit (agent_id, id DESC);
"""


class MemoryLimitError(ValueError):
    """Raised when a memory write would exceed per-entry or per-agent caps."""


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _require_token(value: str, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} is required")
    return text


class AgentMemoryStore:
    """Thread-safe SQLite store enforcing per-agent entry and byte limits."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        max_entries_per_agent: int = 200,
        max_bytes_per_agent: int = 512 * 1024,
        max_entry_bytes: int = 32 * 1024,
    ) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_entries_per_agent = int(max_entries_per_agent)
        self.max_bytes_per_agent = int(max_bytes_per_agent)
        self.max_entry_bytes = int(max_entry_bytes)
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

    def put(
        self,
        agent_id: str,
        key: str,
        value: str,
        *,
        actor: str | None = None,
    ) -> dict[str, Any]:
        agent = _require_token(agent_id, "agent_id")
        entry_key = _require_token(key, "key")
        text = str(value)
        size_bytes = len(text.encode("utf-8"))
        if size_bytes > self.max_entry_bytes:
            raise MemoryLimitError(
                f"Entry '{entry_key}' is {size_bytes} bytes; limit is {self.max_entry_bytes} bytes"
            )
        now = _now_iso()
        trace_id = current_trace_id()
        actor_value = str(actor).strip() if actor else None

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT size_bytes FROM agent_memory WHERE agent_id = ? AND key = ?",
                (agent, entry_key),
            ).fetchone()
            stats = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total FROM agent_memory WHERE agent_id = ?",
                (agent,),
            ).fetchone()
            old_bytes = int(existing["size_bytes"]) if existing else 0
            new_count = int(stats["cnt"]) + (0 if existing else 1)
            new_total = int(stats["total"]) - old_bytes + size_bytes
            if new_count > self.max_entries_per_agent:
                raise MemoryLimitError(
                    f"Agent '{agent}' reached max entries ({self.max_entries_per_agent})"
                )
            if new_total > self.max_bytes_per_agent:
                raise MemoryLimitError(
                    f"Agent '{agent}' memory would be {new_total} bytes; limit is {self.max_bytes_per_agent} bytes"
                )
            conn.execute(
                """
                INSERT INTO agent_memory (agent_id, key, value, size_bytes, updated_at, updated_by)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_id, key) DO UPDATE SET
                    value = excluded.value,
                    size_bytes = excluded.size_bytes,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (agent, entry_key, text, size_bytes, now, actor_value),
            )
            conn.execute(
                """
                INSERT INTO agent_memory_audit (agent_id, key, action, actor, size_bytes, trace_id, created_at)
                VALUES (?, ?, 'put', ?, ?, ?, ?)
                """,
                (agent, entry_key, actor_value, size_bytes, trace_id, now),
            )
        return {
            "agent_id": agent,
            "key": entry_key,
            "value": text,
            "size_bytes": size_bytes,
            "updated_at": now,
            "updated_by": actor_value,
        }

    def get(self, agent_id: str, key: str) -> dict[str, Any] | None:
        agent = _require_token(agent_id, "agent_id")
        entry_key = _require_token(key, "key")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT agent_id, key, value, size_bytes, updated_at, updated_by FROM agent_memory WHERE agent_id = ? AND key = ?",
                (agent, entry_key),
            ).fetchone()
        return dict(row) if row else None

    def delete(self, agent_id: str, key: str, *, actor: str | None = None) -> bool:
        agent = _require_token(agent_id, "agent_id")
        entry_key = _require_token(key, "key")
        actor_value = str(actor).strip() if actor else None
        now = _now_iso()
        trace_id = current_trace_id()
        with self._lock, self._connect() as conn:
            deleted = (
                conn.execute(
                    "DELETE FROM agent_memory WHERE agent_id = ? AND key = ?",
                    (agent, entry_key),
                ).rowcount
                > 0
            )
            if deleted:
                conn.execute(
                    """
                    INSERT INTO agent_memory_audit (agent_id, key, action, actor, size_bytes, trace_id, created_at)
                    VALUES (?, ?, 'delete', ?, 0, ?, ?)
                    """,
                    (agent, entry_key, actor_value, trace_id, now),
                )
        return deleted

    def list_entries(self, agent_id: str) -> list[dict[str, Any]]:
        agent = _require_token(agent_id, "agent_id")
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT agent_id, key, value, size_bytes, updated_at, updated_by FROM agent_memory WHERE agent_id = ? ORDER BY key",
                (agent,),
            ).fetchall()
        return [dict(r) for r in rows]

    def usage(self, agent_id: str) -> dict[str, Any]:
        agent = _require_token(agent_id, "agent_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total FROM agent_memory WHERE agent_id = ?",
                (agent,),
            ).fetchone()
        return {
            "agent_id": agent,
            "entries": int(row["cnt"]),
            "bytes": int(row["total"]),
            "max_entries": self.max_entries_per_agent,
            "max_bytes": self.max_bytes_per_agent,
            "max_entry_bytes": self.max_entry_bytes,
        }

    def audit_log(self, agent_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        agent = _require_token(agent_id, "agent_id")
        capped = max(1, min(int(limit), 500))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, agent_id, key, action, actor, size_bytes, trace_id, created_at
                FROM agent_memory_audit
                WHERE agent_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (agent, capped),
            ).fetchall()
        return [dict(r) for r in rows]


__all__ = ["AgentMemoryStore", "MemoryLimitError"]
