"""Exercise Studio planning and execution history in a disposable local workspace."""

from tempfile import TemporaryDirectory
from time import sleep

from nexus.core.studio import StudioService


def main():
    with TemporaryDirectory() as root:
        studio = StudioService(root)
        try:
            studio.save_definition(
                "workflows",
                {
                    "id": "check",
                    "name": "Local check",
                    "graph": {
                        "version": 2,
                        "nodes": [{"kind": "delay", "id": "pause", "delay_seconds": 0}],
                    },
                },
            )
            for path in (
                ["workflows", "check", "simulate"],
                ["connector-health"],
                ["workflow-policy"],
            ):
                print(studio.features.get(path, {}, None))
            print(studio.notifications.overview())
            for elapsed in [0.24, 0.3, 0.26, 0.31, 0.25]:
                studio.readiness_tuning.observe((None, "example"), elapsed)
            print(studio.readiness_tuning.estimate((None, "example"), 10))
            print(
                studio.features.post(["workflows", "check", "simulate"], {"input": "example"}, None)
            )
            request = {
                "task": "Local check",
                "kind": "workflow",
                "workflow_id": "check",
                "idempotency_key": "example-launch-0001",
            }
            run = studio.start_run(request)
            assert studio.start_run(request)["id"] == run["id"]
            for _ in range(200):
                if studio.run(run["id"])["status"] == "completed":
                    break
                sleep(0.025)
            else:
                raise RuntimeError("Check did not complete")
            replay = studio.execution.snapshot(run["id"], None)
            print(replay["trace_id"], replay["findings"])
            print(studio.step_rerun.describe(run["id"]))
            print(studio.telemetry.summarize_usage()["breakdown"])
        finally:
            studio.close()


if __name__ == "__main__":
    main()
