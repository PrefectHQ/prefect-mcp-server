"""Tests for work pool diagnostic hints."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from httpx import HTTPError
from prefect import flow
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.actions import WorkPoolCreate
from prefect.states import Late, Pending, Running

from prefect_mcp_server._prefect_client.dashboard import fetch_dashboard
from prefect_mcp_server._prefect_client.work_pools import (
    _work_pool_diagnostic_hints,
    count_active_slots,
    get_work_pools,
)


def test_work_pool_diagnostic_hints_identify_limited_queue_with_workers() -> None:
    hints = _work_pool_diagnostic_hints(
        active_worker_count=1,
        queue_list=[
            {
                "id": "queue-id",
                "name": "default",
                "concurrency_limit": 1,
                "priority": 1,
                "is_paused": False,
            }
        ],
    )

    assert hints
    assert "default" in hints[0]
    assert "concurrency_limit=1" in hints[0]
    assert "likely bottleneck" in hints[0]


def test_work_pool_diagnostic_hints_prioritize_worker_health_without_workers() -> None:
    hints = _work_pool_diagnostic_hints(
        active_worker_count=0,
        queue_list=[
            {
                "id": "queue-id",
                "name": "default",
                "concurrency_limit": 1,
                "priority": 1,
                "is_paused": False,
            }
        ],
    )

    assert "check worker health" in hints[0]


async def test_detailed_work_pool_includes_queue_count() -> None:
    pool = MagicMock(
        id="922c1d22-acc2-443b-b4f5-004b7d0dc4fb",
        name="integration-tests",
        type="kubernetes",
        status="READY",
        is_paused=False,
        concurrency_limit=None,
        description=None,
    )
    queue = MagicMock(
        id="577e97d4-cd9f-4ecc-b4e9-dc7317ac9c96",
        name="default",
        concurrency_limit=None,
        priority=1,
        is_paused=False,
    )
    worker = MagicMock(status="ONLINE")
    client = AsyncMock()
    client.read_work_pools.return_value = [pool]
    client.read_work_queues.return_value = [queue]
    client.read_workers_for_work_pool.return_value = [worker]

    with patch(
        "prefect_mcp_server._prefect_client.work_pools.get_prefect_client"
    ) as get_prefect_client:
        get_prefect_client.return_value.__aenter__.return_value = client
        result = await get_work_pools(
            filter={"id": {"any_": [str(pool.id)]}},
        )

    assert result["success"] is True
    assert result["detail"] is True
    assert result["work_pools"][0]["work_queue_count"] == 1


async def test_used_slots_are_counted(prefect_client: PrefectClient) -> None:
    """A full pool must never look as if it has free slots."""
    pool_name = f"pool-{uuid4()}"
    await prefect_client.create_work_pool(
        WorkPoolCreate(name=pool_name, type="process", concurrency_limit=2)
    )
    queue = await prefect_client.create_work_queue(
        name="limited", work_pool_name=pool_name, concurrency_limit=3
    )

    @flow
    def busy() -> None: ...

    flow_id = await prefect_client.create_flow(busy)
    for queue_name, state in (
        ("limited", Running()),
        ("default", Pending()),
        ("default", Late()),
    ):
        deployment_id = await prefect_client.create_deployment(
            flow_id=flow_id,
            name=f"{queue_name}-{uuid4()}",
            work_pool_name=pool_name,
            work_queue_name=queue_name,
            concurrency_limit=5,
        )
        run = await prefect_client.create_flow_run_from_deployment(deployment_id)
        await prefect_client.set_flow_run_state(run.id, state, force=True)

    pool = await prefect_client.read_work_pool(pool_name)
    result = await get_work_pools(filter={"id": {"any_": [str(pool.id)]}})
    (detail,) = result["work_pools"]
    assert detail["active_slots"] == 2
    assert "is full: 2 of 2 slots" in detail["diagnostic_hints"][0]
    # One of the queue's three slots is in use, so there's no hint about it.
    assert len(detail["diagnostic_hints"]) == 1
    queues = {q["name"]: q.get("active_slots") for q in detail["work_queues"]}
    assert queues == {"limited": 1, "default": None}

    limits = {
        limit["name"]: limit["active_slots"]
        for limit in (await fetch_dashboard())["concurrency_limits"]
    }
    assert limits[pool_name] == 2
    assert limits[f"{pool_name}/{queue.name}"] == 1


async def test_unavailable_slot_count_is_not_zero() -> None:
    client = AsyncMock()
    client.count_flow_runs.side_effect = HTTPError("unavailable")

    assert await count_active_slots(client, uuid4()) is None
