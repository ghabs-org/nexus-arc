"""Record filters give the same answer for file and SQL state, and SQL does the filtering.

Set NEXUS_TEST_POSTGRES_DSN to include a real PostgreSQL server.
"""

import os
import threading
import time
import uuid

import pytest

pytest.importorskip("sqlalchemy")

from nexus.core.studio import StudioService
from nexus.core.studio_state import StudioDurableExecutor

ROWS = [
    {"id": "a", "status": "running", "session_id": "one", "updated_at": "2026-01-01T00:00:00"},
    {"id": "b", "status": "completed", "session_id": "one", "updated_at": "2026-01-04T00:00:00"},
    {"id": "c", "status": "queued", "session_id": "two", "updated_at": "2026-01-03T00:00:00"},
    {"id": "d", "status": "running", "updated_at": "2026-01-02T00:00:00"},
    {"id": "e", "session_id": None},
]


POSTGRES = os.getenv("NEXUS_TEST_POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not POSTGRES, reason="NEXUS_TEST_POSTGRES_DSN is not set")
SQL = ["sqlite", pytest.param("postgres", marks=needs_postgres)]


def start(kind, tmp_path):
    options = {}
    if kind != "files":
        url = POSTGRES if kind == "postgres" else f"sqlite:///{tmp_path}/state.db"
        options["state_options"] = {"url": url, "namespace": uuid.uuid4().hex, "workers": 0}
    return StudioService(tmp_path / "work", state_dir=tmp_path / "state", **options)


@pytest.fixture(params=["files", *SQL])
def studio(request, tmp_path):
    service = start(request.param, tmp_path)
    for row in ROWS:
        service._write(service._path("samples", row["id"]), row)
    yield service
    service.close()


def ids(rows):
    return [row["id"] for row in rows]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "bcdae"),
        ({"limit": 2}, "bc"),
        ({"status": "running"}, "da"),
        ({"status": ("running", "queued")}, "cda"),
        ({"status": ("running", "queued"), "limit": 1}, "c"),
        ({"session_id": "one", "status": "running"}, "a"),
        ({"session_id": None}, "de"),
        ({"session_id": ("two", None)}, "cde"),
        ({"without": {"status": ("running", "queued")}}, "be"),
        ({"keep": lambda row: row.get("session_id") == "one"}, "ba"),
        ({"keep": lambda row: row.get("session_id") == "one", "limit": 1}, "b"),
        ({"status": "missing"}, ""),
    ],
)
def test_filters(studio, arguments, expected):
    assert ids(studio.records("samples", **arguments)) == list(expected)


@pytest.mark.parametrize("kind", SQL)
def test_sql_limit_does_not_load_the_whole_collection(kind, tmp_path):
    service = start(kind, tmp_path)
    try:
        for number in range(300):
            service._write(
                service._path("samples", f"n{number}"),
                {"id": f"n{number}", "updated_at": f"2026-01-01T00:00:00.{number:06d}"},
            )
        assert len(service.sql_state.records("samples", 5)) == 5
        seen = []
        found = service.records("samples", limit=3, keep=lambda row: seen.append(row) or True)
        assert ids(found) == ["n299", "n298", "n297"]
        assert len(seen) == 3
    finally:
        service.close()


def test_file_listing_reads_changed_and_shown_records_only(tmp_path, monkeypatch):
    service = StudioService(tmp_path / "work", state_dir=tmp_path / "state")
    try:

        def save(number, updated):
            service._write(
                service._path("samples", f"n{number}"),
                {"id": f"n{number}", "updated_at": f"2026-01-01T00:00:00.{updated:06d}"},
            )

        for number in range(50):
            save(number, number)
        assert ids(service.records("samples", limit=2)) == ["n49", "n48"]
        reads, read = [], service._read
        monkeypatch.setattr(service, "_read", lambda path: reads.append(path.stem) or read(path))
        assert ids(service.records("samples", limit=2)) == ["n49", "n48"]
        assert reads == ["n49", "n48"]
        reads.clear()
        save(3, 100)
        service._path("samples", "n49").unlink()
        assert ids(service.records("samples", limit=2)) == ["n3", "n48"]
        assert reads == ["n3", "n3", "n48"]
        service._path("samples", "n48").write_text("{broken")
        assert ids(service.records("samples", limit=2)) == ["n3", "n47"]
    finally:
        service.close()


class Store:
    """Counts what idle workers ask the database for."""

    def __init__(self):
        self.reaps = self.claims = 0
        self.jobs, self.error, self.lock = [], None, threading.Lock()

    def reap(self, on_interrupted):
        with self.lock:
            self.reaps += 1
        return 0

    def claim(self, lease_seconds):
        with self.lock:
            self.claims += 1
            if self.error:
                raise self.error
            return self.jobs.pop() if self.jobs else None

    def enqueue(self, run_id, payload, session_id):
        self.jobs.append(
            {"run_id": run_id, "payload": payload, "session_id": session_id, "token": "t"}
        )

    def finish(self, run_id, token):
        pass


class Studio:
    def __init__(self, store):
        self.sql_state, self.ran = store, threading.Event()

    def save_unsuccessful_turn(self, run_id, payload):
        pass

    def _execute(self, run_id, payload, session_id):
        self.ran.set()


@pytest.fixture
def workers(monkeypatch):
    monkeypatch.setattr(StudioDurableExecutor, "busy_window", 0.0)
    store = Store()
    studio = Studio(store)
    executor = StudioDurableExecutor(studio, workers=4)
    yield executor, store, studio
    executor.shutdown()


def test_idle_workers_rarely_query_the_database(workers):
    executor, store, studio = workers
    time.sleep(1.5)
    assert store.reaps == 1
    assert store.claims <= 12


def test_queued_work_wakes_an_idle_worker(workers, monkeypatch):
    executor, store, studio = workers
    monkeypatch.setattr(StudioDurableExecutor, "idle_poll", 30)
    time.sleep(1.3)  # every worker is now in the long wait
    executor.submit(studio._execute, "run", {}, "session")
    assert studio.ran.wait(1)


def test_worker_errors_are_logged_and_retried_more_slowly(workers, caplog):
    executor, store, studio = workers
    store.error = RuntimeError("database is away")
    time.sleep(2.5)
    failures = [record for record in caplog.records if "could not run or claim" in record.message]
    assert 4 <= len(failures) <= 16
    store.error = None
    executor.submit(studio._execute, "run", {}, "session")
    assert studio.ran.wait(6)
