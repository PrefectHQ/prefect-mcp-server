"""Work pool functionality for Prefect MCP server."""

from typing import Any
from uuid import UUID

from httpx import HTTPStatusError
from prefect.exceptions import ObjectNotFound

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server._prefect_client.utils import is_detail_query
from prefect_mcp_server.types import (
    WorkPoolDetail,
    WorkPoolResult,
    WorkPoolsResult,
    WorkQueueInfo,
)


async def get_work_pool(
    work_pool_name: str,
    workspace_id: UUID | None = None,
) -> WorkPoolResult:
    """Get detailed information about a work pool including concurrency limits."""
    try:
        async with get_prefect_client(workspace_id=workspace_id) as client:
            # Get work pool details
            work_pool = await client.read_work_pool(work_pool_name=work_pool_name)

            # Get work queues for this pool
            work_queues = await client.read_work_queues(work_pool_name=work_pool_name)

            # ONLINE records a heartbeat, independent of queue polls.
            workers = await client.read_workers_for_work_pool(
                work_pool_name=work_pool_name
            )
            active_worker_count = len([w for w in workers if w.status == "ONLINE"])

            # Build work queue info list with concurrency details
            queue_list: list[WorkQueueInfo] = []
            for queue in work_queues:
                queue_info: WorkQueueInfo = {
                    "id": str(queue.id),
                    "name": queue.name,
                    "concurrency_limit": queue.concurrency_limit,
                    "priority": queue.priority,
                    "is_paused": queue.is_paused,
                    "last_polled": queue.last_polled.isoformat()
                    if queue.last_polled
                    else None,
                }
                queue_list.append(queue_info)

            diagnostic_hints = _work_pool_diagnostic_hints(
                active_worker_count=active_worker_count,
                queue_list=queue_list,
            )

            # Build detailed work pool info
            work_pool_detail: WorkPoolDetail = {
                "id": str(work_pool.id),
                "name": work_pool.name,
                "type": work_pool.type,
                "status": work_pool.status,
                "is_paused": work_pool.is_paused,
                "concurrency_limit": work_pool.concurrency_limit,
                "work_queues": queue_list,
                "work_queue_count": len(queue_list),
                "active_workers": active_worker_count,
                "diagnostic_hints": diagnostic_hints,
                "description": work_pool.description,
            }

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
            from prefect.client.schemas.filters import WorkPoolFilter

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
                    # Full detail: fetch workers and queues per pool
                    workers = await client.read_workers_for_work_pool(
                        work_pool_name=work_pool.name
                    )
                    active_worker_count = len(
                        [w for w in workers if w.status == "ONLINE"]
                    )

                    work_queues = await client.read_work_queues(
                        work_pool_name=work_pool.name
                    )

                    queue_list: list[WorkQueueInfo] = []
                    for queue in work_queues:
                        queue_info: WorkQueueInfo = {
                            "id": str(queue.id),
                            "name": queue.name,
                            "concurrency_limit": queue.concurrency_limit,
                            "priority": queue.priority,
                            "is_paused": queue.is_paused,
                            "last_polled": queue.last_polled.isoformat()
                            if queue.last_polled
                            else None,
                        }
                        queue_list.append(queue_info)

                    diagnostic_hints = _work_pool_diagnostic_hints(
                        active_worker_count=active_worker_count,
                        queue_list=queue_list,
                    )

                    work_pool_list.append(
                        {
                            "id": str(work_pool.id),
                            "name": work_pool.name,
                            "type": work_pool.type,
                            "status": work_pool.status,
                            "is_paused": work_pool.is_paused,
                            "concurrency_limit": work_pool.concurrency_limit,
                            "work_queues": queue_list,
                            "work_queue_count": len(queue_list),
                            "active_workers": active_worker_count,
                            "diagnostic_hints": diagnostic_hints,
                            "description": work_pool.description,
                        }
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
        if queue["concurrency_limit"] is not None:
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
    if active_worker_count:
        hints.append(
            "active_workers counts ONLINE workers by heartbeat. It does not measure "
            "queue polling or whether a worker claimed a particular run. "
            "last_polled can update even if a poll returns no runs. This timestamp "
            "can lag the response, so null does not prove the queue was never polled. "
            "Neither a heartbeat nor a missing start time diagnoses a worker failure. "
            "Check queue history and worker logs before recommending a restart."
        )
    return hints
