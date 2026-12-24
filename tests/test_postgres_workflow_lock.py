"""Workflow locking against a real server. Set NEXUS_TEST_POSTGRES_DSN to run it."""

import asyncio
import os
import uuid

import pytest

pytest.importorskip("psycopg2")

from nexus.adapters.storage.locking import WorkflowBusyError  # noqa: E402
from nexus.adapters.storage.postgres import PostgreSQLStorageBackend  # noqa: E402
from nexus.core.models import StepStatus, Workflow  # noqa: E402
from nexus.core.workflow import WorkflowEngine  # noqa: E402
from tests.test_workflow_engine_guards import step  # noqa: E402

DSN = os.getenv("NEXUS_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="NEXUS_TEST_POSTGRES_DSN is not set")


async def test_two_workers_do_not_lose_updates():
    # A pool of one: a lock holder must still be able to load and save.
    engines = [WorkflowEngine(PostgreSQLStorageBackend(DSN, pool_size=1)) for _ in range(2)]
    for _ in range(10):
        identity = "lock-" + uuid.uuid4().hex
        steps = [step(1, "a"), step(2, "b", parallel_with=["a"]), step(3, "c")]
        await engines[0].create_workflow(
            Workflow(id=identity, name="wf", version="1", steps=steps)
        )
        await engines[0].start_workflow(identity)
        await asyncio.gather(
            engines[0].complete_step(identity, 1, {"value": 1}),
            engines[1].complete_step(identity, 2, {"value": 2}),
            engines[1].complete_step(identity, 1, {"value": "duplicate"}),
        )
        workflow = await engines[1].get_workflow(identity)
        assert [item.outputs.get("value") for item in workflow.steps[1:2]] == [2]
        assert workflow.steps[0].outputs["value"] in {1, "duplicate"}
        assert workflow.steps[2].status == StepStatus.RUNNING


async def test_lock_is_exclusive_until_released():
    first, second = PostgreSQLStorageBackend(DSN), PostgreSQLStorageBackend(DSN)

    async def wait():
        blocked = second.workflow_lock("busy")
        blocked._timeout = 0.2
        async with blocked:
            pass

    release = await asyncio.to_thread(first.workflow_lock("busy")._acquire)
    with pytest.raises(WorkflowBusyError):
        await wait()
    release()
    await wait()
