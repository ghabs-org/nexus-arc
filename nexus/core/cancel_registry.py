"""Cross-worker run cancellation registry backed by shared SQLite."""

from __future__ import annotations

import os
import socket
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_cancellations (
    run_id          TEXT PRIMARY KEY,
    requested_by    TEXT,
    reason          TEXT,
    origin_worker   TEXT NOT NULL,
    requested_at    TEXT NOT NULL,
    acknowledged_by TEXT,
    acknowledged_at TEXT
);
"""


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


class CancelRegistry:
    """Shared cancellation intent table so any worker can cancel a run on another."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        worker_id: str | None = None,
    ) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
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

    def request_cancel(
        self,
        run_id: str,
        *,
        requested_by: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        identity = str(run_id or "").strip()
        if not identity:
            raise ValueError("run_id is required")
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO run_cancellations
                    (run_id, requested_by, reason, origin_worker, requested_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (identity, requested_by, reason, self.worker_id, now),
            )
            row = conn.execute(
                "SELECT * FROM run_cancellations WHERE run_id = ?",
                (identity,),
            ).fetchone()
        return dict(row)

    def is_cancelled(self, run_id: str) -> bool:
        return self.get(run_id) is not None

    def get(self, run_id: str) -> dict[str, Any] | None:
        identity = str(run_id or "").strip()
        if not identity:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM run_cancellations WHERE run_id = ?",
                (identity,),
            ).fetchone()
        return dict(row) if row else None

    def pending_for_runs(self, run_ids: Iterable[str]) -> list[str]:
        ids = [str(r).strip() for r in run_ids if str(r).strip()]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT run_id FROM run_cancellations WHERE acknowledged_at IS NULL AND run_id IN ({placeholders})",
                ids,
            ).fetchall()
        return [str(r["run_id"]) for r in rows]

    def acknowledge(self, run_id: str) -> bool:
        identity = str(run_id or "").strip()
        if not identity:
            return False
        now = _now_iso()
        with self._lock, self._connect() as conn:
            return (
                conn.execute(
                    """
                    UPDATE run_cancellations
                    SET acknowledged_by = ?, acknowledged_at = ?
                    WHERE run_id = ? AND acknowledged_at IS NULL
                    """,
                    (self.worker_id, now, identity),
                ).rowcount
                > 0
            )


__all__ = ["CancelRegistry"]
