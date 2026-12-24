"""Old finished runs go with their details; everything else stays."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from nexus.core.studio import StudioService
from nexus.core.studio_retention import DETAILS, FINISHED, STEPS, USERS


@pytest.fixture(params=["files", "sql"])
def studio(request, tmp_path):
    options = {}
    if request.param == "sql":
        url = os.environ.get("NEXUS_STUDIO_TEST_DATABASE_URL")
        options["state_options"] = {
            "url": url or f"sqlite:///{tmp_path}/state.sqlite",
            "namespace": uuid.uuid4().hex,
        }
    service = StudioService(tmp_path, **options)
    yield service
    service.close()


def ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def add_run(studio, identity, days, *, status="completed", kind="workflow", **fields):
    record = {"id": identity, "kind": kind, "task": "t", "status": status, "updated_at": ago(days), **fields}
    studio._write(studio._path("runs", identity), record)
    for collection in DETAILS:
        studio._write(
            studio._path(collection, identity), {"id": identity, "runtime_id": f"w-{identity}"}
        )
    for collection in (*STEPS, "invocation-traces", "tool-traces", "audit-records"):
        studio._write(
            studio._path(collection, f"{identity}-1"), {"id": f"{identity}-1", "run_id": identity}
        )
    studio._write(studio._path("yaml-runtime", f"w-{identity}"), {"id": f"w-{identity}"})
    studio._write(
        studio._path("yaml-audit", f"{identity}-a"), {"workflow_id": f"w-{identity}"}
    )


def left(studio, collection):
    return {
        row.get("run_id") or row["id"] for row in studio.records(collection, limit=None)
    }


def test_a_sweep_removes_old_finished_runs_and_their_details_only(studio):
    add_run(studio, "old", 91)
    add_run(studio, "recent", 89)
    for status in ("queued", "running", "waiting"):
        add_run(studio, status, 400, status=status)
    studio._write(
        studio._path("sessions", "chat"),
        {"id": "chat", "updated_at": ago(400), "messages": [{"role": "assistant", "content": "hi", "run_id": "old"}]},
    )
    kept = {"recent", "queued", "running", "waiting"}
    assert studio.retention.sweep(90) == 1
    assert left(studio, "runs") == kept
    for collection in (*DETAILS, *STEPS):
        assert left(studio, collection) == kept, collection
    assert left(studio, "yaml-runtime") == {f"w-{name}" for name in kept}
    assert not studio._path("yaml-audit", "old-a").exists()
    assert studio._path("yaml-audit", "recent-a").exists()
    for collection in ("invocation-traces", "tool-traces", "audit-records"):
        assert left(studio, collection) == kept | {"old"}, collection
    assert studio.session("chat")["messages"][0]["content"] == "hi"
    with pytest.raises(FileNotFoundError, match="removed after"):
        studio.run("old")
    assert studio.retention.sweep(90) == 0


def test_a_run_that_something_still_uses_stays(studio):
    for collection in USERS:
        add_run(studio, f"u-{collection}", 200)
        studio._write(studio._path(collection, f"u-{collection}"), {"id": f"u-{collection}"})
    add_run(studio, "built", 200, kind="build", build_id="b1")
    studio._write(studio._path("builds", "b1"), {"id": "b1", "status": "saved"})
    add_run(studio, "rated", 200, kind="chat")
    studio._write(
        studio._path("response-feedback", "f"), {"id": "f", "run_id": "rated", "rating": 1}
    )
    add_run(studio, "gone", 200, kind="build", build_id="deleted")
    seen = studio.retention.preview(90, None)
    assert (seen["remove"], seen["kinds"], seen["still_used"]) == (1, {"build": 1}, len(USERS) + 2)
    assert len(left(studio, "runs")) == len(USERS) + 3  # A preview removes nothing.
    assert studio.retention.sweep(90) == 1
    assert "gone" not in left(studio, "runs") and len(left(studio, "runs")) == len(USERS) + 2


def test_many_runs_are_removed_in_batches_and_totals_survive(studio, monkeypatch):
    monkeypatch.setattr("nexus.core.studio_retention.BATCH", 2)
    for index, status in enumerate((*FINISHED, "completed")):
        add_run(studio, f"r{index}", 100, status=status)
    before = studio.telemetry.export_prometheus_metrics(None)
    assert 'nexus_runs_total{kind="workflow",status="completed"} 2' in before
    assert studio.retention.sweep(90) == 5
    assert studio.telemetry.export_prometheus_metrics(None) == before


def test_the_first_sweep_waits_and_a_saved_setting_applies(studio):
    add_run(studio, "old", 100)
    assert studio.retention.status(None)["days"] == 90
    assert studio.retention.tick() == 0  # A new workspace has a week to change it.
    assert studio.retention.status(None)["starts_at"] > datetime.now(UTC).isoformat()
    assert left(studio, "runs") == {"old"}

    keep_all = studio.retention.save({"revision": 0, "days": None}, None)
    assert keep_all["days"] is None and studio.retention.tick() == 0
    with pytest.raises(ValueError, match="Refresh"):
        studio.retention.save({"revision": 0, "days": 5}, None)
    for wrong in (0, -1, True, "5", 1.5, 100_000):
        with pytest.raises(ValueError, match="days"):
            studio.retention.save({"revision": 1, "days": wrong}, None)
    studio.retention.save({"revision": 1, "days": 99}, None)
    assert studio.retention.tick() == 1
    assert left(studio, "runs") == set()


def test_only_an_owner_changes_or_previews_it(studio):
    from types import SimpleNamespace

    from nexus.core.studio_team import NexusTeamPolicy, TeamAccessError

    builder, owner = ({"nexus_id": n, "role": r} for n, r in (("bo", "builder"), ("ann", "owner")))
    studio.team = SimpleNamespace(bindings={"ann": "owner", "bo": "builder"})
    try:
        for call in (
            lambda: studio.retention.save({"revision": 0, "days": 1}, builder),
            lambda: studio.retention.preview(1, builder),
        ):
            with pytest.raises(PermissionError, match="owner"):
                call()
        assert not studio.retention.status(builder)["can_edit"]
        assert studio.retention.save({"revision": 0, "days": 30}, owner)["days"] == 30
    finally:
        studio.team = None
    identity = SimpleNamespace(
        get_session_and_setup_status=lambda _: {"exists": False},
        has_project_access=lambda *_: True,
    )
    policy = NexusTeamPolicy(
        project_key="sample",
        public_url="https://studio.example.test",
        login_url="https://studio.example.test/login?next=/",
        bindings={"ann": "owner", "bo": "builder"},
        manager=identity,
    )
    for route in ("/api/workbench/retention/save", "/api/workbench/retention/preview"):
        with pytest.raises(TeamAccessError, match="owner"):
            policy.authorize(builder, route)
        policy.authorize(owner, route)
