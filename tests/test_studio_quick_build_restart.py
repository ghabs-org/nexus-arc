"""Verify retry recovery on Studio's transactional backend without a live database."""

from nexus.core.studio import StudioService
from nexus.core.studio_quick_build_api import QuickBuildAPI
from tests.test_quick_build import Model
from tests.test_studio_team import team, wait  # noqa: F401


def test_sql_recovery_after_restart(tmp_path, team):  # noqa: F811
    _, policy, _, _, _ = team
    model = Model()
    policy.provider = lambda name, payload, builder=False: model

    def start(workers):
        return StudioService(
            tmp_path / "sql-project",
            team_policy=policy,
            state_dir=tmp_path / "sql-private",
            state_options={
                "url": "sqlite:///" + str(tmp_path / "quick-build.sqlite"),
                "namespace": "quick-build-test",
                "workers": workers,
            },
        )

    args = {"request_id": "sql-recovery", "task": "Prepare research drafts"}
    first = start(0)
    try:
        token = first.api_tokens.create(
            {"name": "drafts", "role": "operator"}, {"nexus_id": "owner", "role": "owner"}
        )["token"]
        actor = first.api_tokens.principal("Bearer " + token)
        receipt = QuickBuildAPI(first).submit(actor, args)
        assert receipt["status"] == "queued"
        assert not model.calls
    finally:
        first.close()

    second = start(1)
    try:
        actor = second.api_tokens.principal("Bearer " + token)
        api = QuickBuildAPI(second)
        recovered = api.submit(actor, args)
        assert recovered["run_id"] == receipt["run_id"]
        assert recovered["build_id"] == receipt["build_id"]
        run = wait(second, {"id": recovered["run_id"]})
        assert run["status"] == "completed", run
        assert api.submit(actor, args)["status"] == "completed"
        assert len(model.calls) == len(second.records("runs")) == 1
        assert second.builder.get(receipt["build_id"])["status"] == "draft"
    finally:
        second.close()
