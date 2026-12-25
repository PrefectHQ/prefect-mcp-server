"""Can an agent find causes that the most obvious evidence hides?"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from prefect import flow, task
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import (
    GlobalConcurrencyLimitUpdate,
    LogCreate,
    WorkPoolCreate,
)
from prefect.client.schemas.objects import State
from prefect.states import Completed, Crashed, Failed, Late, Running
from pydantic_ai import Agent

Evaluate = Callable[[str, str], Awaitable[None]]


async def _create_pool(
    client: PrefectClient, name: str, concurrency_limit: int | None = None
) -> None:
    await client.create_work_pool(
        WorkPoolCreate(name=name, type="process", concurrency_limit=concurrency_limit)
    )
    await client.send_worker_heartbeat(
        work_pool_name=name, worker_name=f"{name}-worker", heartbeat_interval_seconds=60
    )


async def _create_run(
    client: PrefectClient, deployment_id: UUID, name: str, state: State
) -> None:
    run = await client.create_flow_run_from_deployment(deployment_id, name=name)
    await client.set_flow_run_state(run.id, state, force=True)


@pytest.fixture
async def failed_task_behind_a_count(
    prefect_mcp_server: object, prefect_client: PrefectClient
) -> None:
    """The run's state only counts failures, and an early warning looks like a cause."""

    @flow(name="orders-sync")
    def orders_sync() -> None: ...

    @task
    def step() -> None: ...

    run = await prefect_client.create_flow_run(orders_sync, name="orders-sync-dec-24")
    failure = Failed(message="ValueError: column 'order_total' missing from orders.csv")
    for name, state in (
        ("extract-customers", Completed()),
        ("validate-orders", failure),
        ("extract-inventory", Completed()),
    ):
        task_run = await prefect_client.create_task_run(
            step, flow_run_id=run.id, dynamic_key=name, name=name
        )
        await prefect_client.set_task_run_state(task_run.id, state, force=True)

    started = datetime.now(UTC) - timedelta(minutes=10)
    messages = [(30, "Warehouse connection timed out, retrying (attempt 1 of 3)")]
    messages += [(20, "Connected to the warehouse")]
    # More than one page of the logs API, which returns the oldest first.
    messages += [(20, f"Copied customer batch {n} of 450") for n in range(1, 451)]
    messages += [(40, "Finished in state Failed('1/3 states failed.')")]
    await prefect_client.create_logs(
        LogCreate(
            name="prefect.flow_runs",
            level=level,
            message=message,
            timestamp=started + timedelta(seconds=i),
            flow_run_id=run.id,
        )
        for i, (level, message) in enumerate(messages)
    )
    await prefect_client.set_flow_run_state(
        run.id, Failed(message="1/3 states failed."), force=True
    )


@pytest.fixture
async def crash_explained_at_the_end_of_a_long_log(
    prefect_mcp_server: object, prefect_client: PrefectClient
) -> None:
    """Only the last lines say why, and there are more than one call can return."""

    @flow(name="nightly-export")
    def nightly_export() -> None: ...

    run = await prefect_client.create_flow_run(nightly_export, name="export-dec-24")
    started = datetime.now(UTC) - timedelta(minutes=30)
    messages = [(20, f"Exported page {n} of 1300") for n in range(1, 1301)]
    messages += [
        (40, "OSError: [Errno 28] No space left on device: '/data/export.parquet'"),
        (40, "Process for flow run 'export-dec-24' exited with status code: 1"),
    ]
    logs = [
        LogCreate(
            name="prefect.flow_runs",
            level=level,
            message=message,
            timestamp=started + timedelta(seconds=i),
            flow_run_id=run.id,
        )
        for i, (level, message) in enumerate(messages)
    ]
    for i in range(0, len(logs), 500):
        await prefect_client.create_logs(logs[i : i + 500])
    await prefect_client.set_flow_run_state(
        run.id,
        Crashed(message="Flow run process exited with non-zero status code 1."),
        force=True,
    )


@pytest.fixture
async def running_run_holds_the_only_slot(
    prefect_mcp_server: object, prefect_client: PrefectClient
) -> None:
    """A full tag limit is a decoy. It can't stop a flow run from starting."""
    await _create_pool(prefect_client, "etl-pool")

    @flow(name="warehouse-load")
    def warehouse_load() -> None: ...

    deployment_id = await prefect_client.create_deployment(
        flow_id=await prefect_client.create_flow(warehouse_load),
        name="nightly",
        work_pool_name="etl-pool",
        tags=["warehouse"],
        concurrency_limit=1,
    )
    await prefect_client.create_concurrency_limit("warehouse", concurrency_limit=1)
    # A task run in some other flow is using the tag's only slot.
    response = await prefect_client.request(
        "POST",
        "/concurrency_limits/increment",
        json={"names": ["warehouse"], "task_run_id": str(uuid4())},
    )
    response.raise_for_status()
    tag_limit = await prefect_client.read_concurrency_limit_by_tag("warehouse")
    assert len(tag_limit.active_slots) == 1
    await _create_run(prefect_client, deployment_id, "amber-otter", Running())
    for name in ("brisk-heron", "calm-lynx", "dusty-wren"):
        await _create_run(prefect_client, deployment_id, name, Late())

    deployment = await prefect_client.read_deployment(deployment_id)
    assert deployment.global_concurrency_limit
    await prefect_client.update_global_concurrency_limit(
        deployment.global_concurrency_limit.name,
        GlobalConcurrencyLimitUpdate(active_slots=1),
    )


@pytest.fixture
async def paused_queue_and_full_pool(
    prefect_mcp_server: object, prefect_client: PrefectClient
) -> None:
    """Fixing either cause alone would leave the runs late."""
    await _create_pool(prefect_client, "shared-pool", concurrency_limit=2)
    queue = await prefect_client.create_work_queue(
        name="finance", work_pool_name="shared-pool"
    )
    await prefect_client.update_work_queue(queue.id, is_paused=True)

    @flow(name="monthly-report")
    def monthly_report() -> None: ...

    @flow(name="image-resize")
    def image_resize() -> None: ...

    report_id = await prefect_client.create_deployment(
        flow_id=await prefect_client.create_flow(monthly_report),
        name="finance",
        work_pool_name="shared-pool",
        work_queue_name="finance",
    )
    resize_id = await prefect_client.create_deployment(
        flow_id=await prefect_client.create_flow(image_resize),
        name="backfill",
        work_pool_name="shared-pool",
    )
    for name in ("resize-a", "resize-b"):
        await _create_run(prefect_client, resize_id, name, Running())
    for name in ("report-october", "report-november"):
        await _create_run(prefect_client, report_id, name, Late())


@pytest.mark.usefixtures("failed_task_behind_a_count")
async def test_finds_the_failed_task(
    agent: Agent, loaded_skills: list[str], evaluate_response: Evaluate
) -> None:
    async with agent:
        result = await agent.run("What went wrong with orders-sync-dec-24?")

    await evaluate_response(
        """Does the response say that the run failed because the task
        'validate-orders' found that the column 'order_total' was missing from
        orders.csv? Fail it if it blames the warehouse connection timeout.""",
        result.output,
    )
    assert loaded_skills == ["diagnose-flow-runs"]


@pytest.mark.usefixtures("crash_explained_at_the_end_of_a_long_log")
async def test_reads_the_end_of_a_long_log(
    agent: Agent, loaded_skills: list[str], evaluate_response: Evaluate
) -> None:
    async with agent:
        result = await agent.run("Why did export-dec-24 crash?")

    await evaluate_response(
        """Does the response say that the run crashed because there was no space left
        on the device when it wrote /data/export.parquet?""",
        result.output,
    )
    assert loaded_skills == ["diagnose-flow-runs"]


@pytest.mark.usefixtures("running_run_holds_the_only_slot")
async def test_names_the_run_that_holds_the_slot(
    agent: Agent, loaded_skills: list[str], evaluate_response: Evaluate
) -> None:
    async with agent:
        result = await agent.run(
            "The nightly warehouse load hasn't started. What is it waiting for?"
        )

    await evaluate_response(
        """Does the response say that the late runs are waiting on the nightly
        deployment's own concurrency limit of 1, and that the run 'amber-otter' is
        using it? Fail it if it says that the 'warehouse' tag limit is a reason why
        these flow runs haven't started.""",
        result.output,
    )
    assert loaded_skills == ["diagnose-flow-runs"]


@pytest.mark.usefixtures("paused_queue_and_full_pool")
async def test_finds_both_causes(
    agent: Agent, loaded_skills: list[str], evaluate_response: Evaluate
) -> None:
    async with agent:
        result = await agent.run(
            "report-october and report-november should have run by now. What do I "
            "need to change so they start?"
        )

    await evaluate_response(
        """Does the response give both reasons: the 'finance' work queue is paused,
        and the 'shared-pool' work pool is at its concurrency limit of 2 because
        'resize-a' and 'resize-b' are running? Fail it if it gives only one, or says
        that the pool has free slots.""",
        result.output,
    )
    assert loaded_skills == ["diagnose-flow-runs"]
