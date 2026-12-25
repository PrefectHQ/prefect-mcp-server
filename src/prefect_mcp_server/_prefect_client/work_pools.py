"""Work pool functionality for Prefect MCP server."""

from typing import Any
from uuid import UUID

from httpx import HTTPError, HTTPStatusError
from prefect.client.orchestration import PrefectClient
from prefect.client.schemas.filters import (
    FlowRunFilter,
    FlowRunFilterState,
    FlowRunFilterStateType,
    WorkPoolFilter,
    WorkPoolFilterId,
    WorkQueueFilter,
    WorkQueueFilterId,
)
from prefect.client.schemas.objects import StateType, WorkPool
from prefect.exceptions import ObjectNotFound

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server._prefect_client.utils import is_detail_query
from prefect_mcp_server.types import (
    WorkPoolDetail,
    WorkPoolResult,
    WorkPoolsResult,
    WorkQueueInfo,
)


async def count_active_slots(
    client: PrefectClient, work_pool_id: UUID, work_queue_id: UUID | None = None
) -> int | None:
    """Count the runs using a work pool's or queue's concurrency slots.

    Returns None if the count isn't available, because 0 would mean free slots.
    """
    try:
        return await client.count_flow_runs(
            # The states that Prefect's scheduler counts against these limits.
            flow_run_filter=FlowRunFilter(
                state=FlowRunFilterState(
                    type=FlowRunFilterStateType(
                        any_=[StateType.PENDING, StateType.RUNNING]
                    )
                )
            ),
            work_pool_filter=WorkPoolFilter(id=WorkPoolFilterId(any_=[work_pool_id])),
            work_queue_filter=WorkQueueFilter(
                id=WorkQueueFilterId(any_=[work_queue_id])
            )
            if work_queue_id
            else None,
        )
    except HTTPError:
        return None


async def _read_work_pool_detail(
    client: PrefectClient, work_pool: WorkPool
) -> WorkPoolDetail:
    """Add a work pool's queues, workers and used slots to its summary."""
    work_queues = await client.read_work_queues(work_pool_name=work_pool.name)
    workers = await client.read_workers_for_work_pool(work_pool_name=work_pool.name)
    active_worker_count = len([w for w in workers if w.status == "ONLINE"])

    queue_list: list[WorkQueueInfo] = []
    for queue in work_queues:
        queue_info: WorkQueueInfo = {
            "id": str(queue.id),
            "name": queue.name,
            "concurrency_limit": queue.concurrency_limit,
            "priority": queue.priority,
            "is_paused": queue.is_paused,
        }
        if queue.concurrency_limit is not None:
            queue_info["active_slots"] = await count_active_slots(
                client, work_pool.id, queue.id
            )
        queue_list.append(queue_info)

    detail: WorkPoolDetail = {
        "id": str(work_pool.id),
        "name": work_pool.name,
        "type": work_pool.type,
        "status": work_pool.status,
        "is_paused": work_pool.is_paused,
        "concurrency_limit": work_pool.concurrency_limit,
        "work_queues": queue_list,
        "work_queue_count": len(queue_list),
        "active_workers": active_worker_count,
        "diagnostic_hints": _work_pool_diagnostic_hints(
            active_worker_count=active_worker_count,
            queue_list=queue_list,
        ),
        "description": work_pool.description,
    }
    if work_pool.concurrency_limit is not None:
        active_slots = await count_active_slots(client, work_pool.id)
        detail["active_slots"] = active_slots
        if active_slots is not None and active_slots >= work_pool.concurrency_limit:
            detail["diagnostic_hints"] = [
                f"Work pool '{work_pool.name}' is full: {active_slots} of "
                f"{work_pool.concurrency_limit} slots are in use. No other run in it "
                "will start until one ends.",
                *detail["diagnostic_hints"],
            ]
    return detail


async def get_work_pool(
    work_pool_name: str,
    workspace_id: UUID | None = None,
) -> WorkPoolResult:
    """Get detailed information about a work pool including concurrency limits."""
    try:
        async with get_prefect_client(workspace_id=workspace_id) as client:
            # Get work pool details
            work_pool = await client.read_work_pool(work_pool_name=work_pool_name)

            work_pool_detail = await _read_work_pool_detail(client, work_pool)

            return {
                "success": True,
                "work_pool": work_pool_detail,
                "error": None,
            }
    except ObjectNotFound:
        return {
            "success": False,
            "work_pool": None,
            "error": f"Work pool '{work_pool_name}' not found",
        }
    except HTTPStatusError as e:
        return {
            "success": False,
            "work_pool": None,
            "error": f"API error fetching work pool '{work_pool_name}': {e.response.status_code} - {e.response.text}",
        }
    except Exception as e:
        return {
            "success": False,
            "work_pool": None,
            "error": f"Unexpected error fetching work pool '{work_pool_name}': {str(e)}",
        }


async def get_work_pools(
    filter: dict[str, Any] | None = None,
    limit: int = 50,
    workspace_id: UUID | None = None,
) -> WorkPoolsResult:
    """Get work pools with optional filters.

    Returns a list of work pools matching the filters.
    To get a specific work pool by name, use filter={"name": {"any_": ["<pool-name>"]}}
    """
    detail = is_detail_query(filter)

    try:
        async with get_prefect_client(workspace_id=workspace_id) as client:
            # Build filter from JSON if provided
            work_pool_filter = None
            if filter:
                work_pool_filter = WorkPoolFilter.model_validate(filter, extra="forbid")

            # Fetch work pools
            work_pools = await client.read_work_pools(
                work_pool_filter=work_pool_filter,
                limit=limit,
            )

            # Format the work pools
            work_pool_list: list[WorkPoolDetail] = []
            for work_pool in work_pools:
                if detail:
                    work_pool_list.append(
                        await _read_work_pool_detail(client, work_pool)
                    )
                else:
                    # Compact: skip per-pool API calls, just include summary.
                    # Use the status field (READY/NOT_READY) for worker health.
                    work_pool_list.append(
                        {
                            "id": str(work_pool.id),
                            "name": work_pool.name,
                            "type": work_pool.type,
                            "status": work_pool.status,
                            "is_paused": work_pool.is_paused,
                            "concurrency_limit": work_pool.concurrency_limit,
                        }
                    )

            return {
                "success": True,
                "detail": detail,
                "count": len(work_pool_list),
                "work_pools": work_pool_list,
                "error": None,
            }

    except Exception as e:
        return {
            "success": False,
            "count": 0,
            "work_pools": [],
            "error": f"Failed to fetch work pools: {str(e)}",
        }


def _work_pool_diagnostic_hints(
    *,
    active_worker_count: int,
    queue_list: list[WorkQueueInfo],
) -> list[str]:
    hints: list[str] = []
    for queue in queue_list:
        if queue["is_paused"]:
            hints.append(
                f"Work queue '{queue['name']}' is paused; runs assigned to it will not start."
            )
        limit, active_slots = queue["concurrency_limit"], queue.get("active_slots")
        if limit is not None and active_slots is not None:
            if active_slots >= limit:
                hints.append(
                    f"Work queue '{queue['name']}' is full: {active_slots} of {limit} "
                    "slots are in use. No other run in it will start until one ends."
                )
        elif limit is not None:
            if active_worker_count > 0:
                hints.append(
                    f"Work queue '{queue['name']}' has concurrency_limit={queue['concurrency_limit']}. "
                    "If runs assigned to this queue are Late while the work pool has active workers, "
                    "the queue concurrency limit is a likely bottleneck."
                )
            else:
                hints.append(
                    f"Work queue '{queue['name']}' has concurrency_limit={queue['concurrency_limit']}, "
                    "but the work pool has no active workers; check worker health before attributing "
                    "late runs to queue concurrency."
                )
    return hints
