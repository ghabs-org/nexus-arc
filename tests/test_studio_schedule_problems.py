"""A scheduled run that cannot start is shown, and its owner is told in time."""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from nexus.core import studio_team
from nexus.core.studio import StudioService
from nexus.core.studio_resource_lifecycle import marker_id
from nexus.core.studio_schedules import StudioSchedules
from nexus.core.studio_team import NexusTeamPolicy

NOW = datetime.now(UTC).replace(microsecond=0)
ADA = {"nexus_id": "ada", "role": "owner"}
BOB = {"nexus_id": "bob", "role": "operator"}


@pytest.fixture(params=["files", "sql"])
def studio(request, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    policy = NexusTeamPolicy(
        project_key="project",
        public_url="https://studio.test/",
        login_url="https://studio.test/login",
        bindings={"ada": "owner", "bob": "operator"},
        manager=SimpleNamespace(has_project_access=lambda *_: True),
        environment_resolver=lambda user: (
            {"NEXUS_ACCOUNT_AUTH_PROVIDERS": "claude,codex", "HOME": str(home)},
            None,
        ),
        runner_image="worker@sha256:" + "a" * 64,
    )
    monkeypatch.setattr(studio_team, "worker_image_missing", lambda image: False)
    options = {}
    if request.param == "sql":
        options["state_options"] = {
            "url": f"sqlite:///{tmp_path}/state.sqlite",
            "namespace": "problems",
            "workers": 0,
        }
    service = StudioService(
        tmp_path / "project", team_policy=policy, state_dir=tmp_path / "state", **options
    )
    service.home, service.sent, service.launched = home, [], []
    service.save_definition(
        "agents", {"name": "Helper", "provider": "claude-code", "instructions": "secret plan"}
    )
    service.save_definition(
        "workflows",
        {"name": "Digest", "steps": [{"id": "one", "name": "One", "agent_type": "helper"}]},
    )
    monkeypatch.setattr(service.run_alerts, "_usable", lambda *_: {})
    monkeypatch.setattr(
        service.run_alerts, "_send", lambda owner, connector, text: service.sent.append((owner, text))
    )
    service._write(
        service.run_alerts._path("ada"),
        {"owner_id": "ada", "connector_id": "phone", "events": ["approval", "failed"], "revision": 1},
    )

    def launch(data, task, requester=None):
        if service.refuse:
            raise service.refuse
        run = {
            "id": f"run{len(service.launched)}", "kind": "workflow", "status": "running",
            "workflow_id": data["target_id"], "task": task, "requester_nexus_id": requester,
            "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
        }
        service._write(service._path("runs", run["id"]), run)
        service.launched.append(run["id"])
        return run

    service.refuse = None
    monkeypatch.setattr(service.operations, "launch_target", launch)
    yield service
    service.close()


def add_schedule(studio, due, name="Weekly Digest", **data):
    return studio.catalog.save(
        "schedules",
        {
            "name": name,
            "requester_nexus_id": "ada",
            "data": {
                "target_kind": "workflow", "target_id": "digest", "task": "secret task",
                "timezone": "Europe/Rome", "run_at": due.isoformat(), "enabled": True,
                "interval_seconds": 0, **data,
            },
        },
    )


def activate(studio, active, key="workflows:digest"):
    studio._write(
        studio._path("resource-lifecycle", marker_id(key)), {"key": key, "active": active}
    )


def sign_in(studio, seconds):
    end = (time.time() + seconds) * 1000
    (studio.home / ".claude/.credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"expiresAt": end, "refreshTokenExpiresAt": end}})
    )
    studio.operations.schedule_checks.clear()


def tick(studio, now=NOW):
    studio.operations.tick(now)
    studio.run_alerts.tick()


def problem(studio, actor=ADA):
    found = StudioSchedules(studio).problems(actor)
    return found[0] if found else None


def test_an_inactive_build_is_reported_and_the_missed_run_starts_later(studio):
    activate(studio, False)
    item = add_schedule(studio, NOW - timedelta(hours=1))
    assert item["owner_id"] == "ada"
    for _ in range(3):
        tick(studio)
    assert problem(studio)["code"] == "inactive" and problem(studio)["late"]
    assert problem(studio)["message"] == (
        "The workflow digest is saved but not activated. Activate its build in Quick Build."
    )
    [(owner, text)] = studio.sent  # Once, however often the scheduler looks
    assert owner == "ada" and "secret" not in text
    assert text.startswith("Schedule Weekly Digest did not start on ")
    assert "(Europe/Rome): the build it uses is not activated. It starts as soon as" in text
    assert text.endswith("https://studio.test/#schedules")
    [entry] = [i for i in studio.workbench.inbox.items(ADA) if i["kind"] == "schedule"]
    assert (entry["title"], entry["status"], entry["actions"]) == ("Weekly Digest", "did not start", [])

    activate(studio, True)
    tick(studio)
    assert len(studio.launched) == 1 and problem(studio) is None
    assert not [i for i in studio.workbench.inbox.items(ADA) if i["kind"] == "schedule"]
    assert len(studio.sent) == 1


def test_a_far_problem_is_shown_now_and_announced_a_day_ahead(studio):
    activate(studio, False)
    due = NOW + timedelta(days=9)
    add_schedule(studio, due)
    tick(studio)
    assert problem(studio)["code"] == "inactive" and not problem(studio)["late"]
    assert not studio.sent
    tick(studio, due - timedelta(hours=23))
    tick(studio, due - timedelta(hours=22))
    [(_, text)] = studio.sent
    assert "will not be able to start on" in text and "as soon as" not in text
    tick(studio, due + timedelta(minutes=1))
    assert len(studio.sent) == 2 and "did not start" in studio.sent[1][1]


def test_an_expired_sign_in_is_found_a_day_ahead(studio):
    sign_in(studio, -5)
    item = add_schedule(studio, NOW + timedelta(hours=20))
    add_schedule(studio, NOW + timedelta(days=3), name="Later")
    tick(studio)
    [found] = StudioSchedules(studio).problems(ADA)
    assert found["id"] == item["id"] and found["code"] == "sign_in"
    assert "Claude Code sign-in has expired" in found["message"]
    [(_, text)] = studio.sent
    assert "a provider sign-in has expired" in text
    sign_in(studio, 5000)
    tick(studio, NOW + timedelta(seconds=11))
    assert problem(studio) is None and not studio.launched


def test_provider_checks_are_spaced_and_repeated_after_an_edit(studio, monkeypatch):
    calls = []
    monkeypatch.setattr(studio.run_checks, "before_schedule", lambda *a: calls.append(a))
    item = add_schedule(studio, NOW + timedelta(hours=2))
    for _ in range(4):
        tick(studio)
    assert len(calls) == 1
    StudioSchedules(studio).enabled(item["id"], {"enabled": False, "revision": 1})
    tick(studio)
    StudioSchedules(studio).enabled(item["id"], {"enabled": True, "revision": 2})
    tick(studio)
    assert len(calls) == 2


def test_a_schedule_that_fails_every_few_minutes_sends_one_alert_a_day(studio):
    sign_in(studio, -5)
    studio.refuse = PermissionError("secret detail")
    add_schedule(studio, NOW, interval_seconds=300)
    for minute in range(0, 120, 5):
        tick(studio, NOW + timedelta(minutes=minute))
    texts = [text for _, text in studio.sent]
    assert len([t for t in texts if "did not start" in t]) == 1 and len(texts) <= 2
    assert not any("secret" in text for text in texts)
    tick(studio, NOW + timedelta(hours=25))
    assert len([t for _, t in studio.sent if "did not start" in t]) == 2


def test_a_failed_one_time_start_stays_visible_until_the_schedule_is_paused(studio):
    studio.refuse = ValueError("secret prompt value")
    item = add_schedule(studio, NOW)
    tick(studio)
    tick(studio)
    found = problem(studio)
    assert found["code"] == "setup" and found["late"] and "secret" not in found["message"]
    assert "its settings need a review" in studio.sent[0][1] and len(studio.sent) == 1
    StudioSchedules(studio).enabled(item["id"], {"enabled": False, "revision": 1})
    assert problem(studio) is None


def test_a_previous_run_that_waits_for_approval_explains_the_delay(studio):
    add_schedule(studio, NOW, interval_seconds=3600)
    tick(studio)
    tick(studio, NOW + timedelta(hours=2))  # Still running: a normal overlap
    assert problem(studio) is None
    studio._update_run("run0", status="waiting", awaiting_approval=[{"id": "g", "name": "Go"}])
    tick(studio, NOW + timedelta(hours=3))
    assert problem(studio)["code"] == "previous"
    assert any("previous run is still waiting" in text for _, text in studio.sent)
    studio._update_run("run0", status="completed", awaiting_approval=[])
    tick(studio, NOW + timedelta(hours=4))
    assert problem(studio) is None and len(studio.launched) == 2


def test_other_members_see_the_problem_without_its_reason(studio):
    activate(studio, False)
    add_schedule(studio, NOW)
    tick(studio)
    assert problem(studio, BOB)["code"] == "hidden"
    assert problem(studio, BOB)["message"] == "Its owner can see the reason."
    assert not [i for i in studio.workbench.inbox.items(BOB) if i["kind"] == "schedule"]


def test_a_solved_problem_or_switched_off_alert_sends_nothing(studio):
    activate(studio, False)
    add_schedule(studio, NOW)
    studio.operations.tick(NOW)
    activate(studio, True)
    tick(studio)
    assert not studio.sent and len(studio.launched) == 1


def test_a_run_that_is_not_due_is_not_checked_every_second(studio, monkeypatch):
    calls = []
    check = studio.resource_lifecycle.assert_launch
    monkeypatch.setattr(
        studio.resource_lifecycle, "assert_launch", lambda key: calls.append(key) or check(key)
    )
    due = NOW + timedelta(days=3)
    add_schedule(studio, due)
    for second in range(20):
        studio.operations.tick(NOW + timedelta(seconds=second))
    assert len(calls) == 2
    studio.operations.tick(due)  # At its time it starts without waiting
    assert len(studio.launched) == 1


def test_unscoped_dispatch_keeps_three_argument_launcher(studio, monkeypatch):
    calls = []

    def launch(data, task, requester):
        calls.append((data["target_id"], task, requester))
        return {"id": "test-run"}

    monkeypatch.setattr(studio.operations, "launch_target", launch)
    add_schedule(studio, NOW - timedelta(minutes=1))
    StudioSchedules(studio).tick(NOW)
    assert calls == [("digest", "secret task", "ada")]
