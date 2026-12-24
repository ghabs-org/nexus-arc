"""Small SQLite stores release their file after each call (Windows cannot delete an open one)."""

import sqlite3

import pytest

from nexus.connectors.run_as import DelegationGrant
from nexus.connectors.run_as_grants import SqliteGrantStore
from nexus.core.agent_memory import AgentMemoryStore
from nexus.core.cancel_registry import CancelRegistry


@pytest.fixture
def opened(monkeypatch):
    connections, connect = [], sqlite3.connect

    def record(*args, **kwargs):
        connections.append(connect(*args, **kwargs))
        return connections[-1]

    monkeypatch.setattr(sqlite3, "connect", record)
    yield connections
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_agent_memory(opened, tmp_path):
    store = AgentMemoryStore(tmp_path / "memory.sqlite")
    store.put("agent", "key", "value")
    assert store.get("agent", "key")["value"] == "value"
    assert store.delete("agent", "key")


def test_cancel_registry(opened, tmp_path):
    store = CancelRegistry(tmp_path / "cancel.sqlite")
    store.request_cancel("run")
    assert store.get("run")["run_id"] == "run"


def test_run_as_grants(opened, tmp_path):
    store = SqliteGrantStore(tmp_path / "grants.sqlite")
    grant = store.add(
        DelegationGrant(grantor="a", grantee="b", scopes=frozenset({"x"}))
    )
    assert store.get(grant.grant_id).grantee == "b"


def test_an_error_rolls_back_and_still_closes(opened, tmp_path):
    store = AgentMemoryStore(tmp_path / "memory.sqlite")
    with store._connect() as connection:
        connection.execute("CREATE TABLE sample (id)")
    with pytest.raises(RuntimeError), store._connect() as connection:
        connection.execute("INSERT INTO sample VALUES (1)")
        raise RuntimeError
    with store._connect() as connection:
        assert connection.execute("SELECT count(*) FROM sample").fetchone()[0] == 0
