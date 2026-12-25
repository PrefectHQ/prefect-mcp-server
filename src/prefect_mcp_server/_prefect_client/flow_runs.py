"""Flow run operations for the Prefect MCP server."""

from typing import Any
from uuid import UUID

import prefect.main  # noqa: F401
from prefect.client.schemas.filters import LogFilter, LogFilterFlowRunId
from prefect.client.schemas.objects import Log
from prefect.client.schemas.sorting import FlowRunSort, LogSort

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server._prefect_client.utils import is_detail_query
from prefect_mcp_server.types import (
    DeploymentDetail,
    DeploymentInfo,
    FlowRunDetail,
    FlowRunsResult,
    LogEntry,
    LogsResult,
    WorkPoolInfo,
)

# Log level mapping from Python logging levels to readable names
LOG_LEVEL_NAMES = {
    10: "DEBUG",
    20: "INFO",
    30: "WARNING",
    40: "ERROR",
    50: "CRITICAL",
}


# The Prefect API rejects larger pages.
LOG_PAGE_SIZE = 200


def get_log_level_name(level: int | None) -> str | None:
    """Convert numeric log level to readable name."""
    if level is None:
        return None
    return LOG_LEVEL_NAMES.get(level, f"LEVEL_{level}")


async def get_flow_run(
    flow_run_id: str,
    include_logs: bool = False,
    log_limit: int = 100,
    workspace_id: UUID | None = None,
) -> dict[str, Any]:
    """Get detailed information about a flow run.

    Args:
        flow_run_id: The ID of the flow run to retrieve
        include_logs: Whether to include execution logs
        log_limit: Maximum number of log entries to return (default 100)

    Returns:
        Dictionary containing flow run details and optionally logs
    """
    async with get_prefect_client(workspace_id=workspace_id) as client:
        try:
            # Fetch the flow run
            flow_run = await client.read_flow_run(UUID(flow_run_id))

            # Try to get flow name from labels first (no extra API call needed!)
            # This appears to be reliably populated in recent Prefect versions
            flow_name = None
            if flow_run.labels:
                flow_name = flow_run.labels.get("prefect.flow.name")

            # Fallback: fetch flow if we have flow_id but no name in labels
            if not flow_name and flow_run.flow_id:
                flow = await client.read_flow(flow_run.flow_id)
                flow_name = flow.name

            # Calculate duration if both times exist
            duration = None
            if flow_run.start_time and flow_run.end_time:
                duration = (flow_run.end_time - flow_run.start_time).total_seconds()

            result: dict[str, Any] = {
                "success": True,
                "flow_run": {
                    "id": str(flow_run.id),
                    "name": flow_run.name,
                    "flow_name": flow_name,
                    "state_type": flow_run.state_type.value
                    if flow_run.state_type
                    else None,
                    "state_name": flow_run.state_name,
                    "state_message": flow_run.state.message if flow_run.state else None,
                    "created": flow_run.created.isoformat()
                    if flow_run.created
                    else None,
                    "updated": flow_run.updated.isoformat()
                    if flow_run.updated
                    else None,
                    "start_time": flow_run.start_time.isoformat()
                    if flow_run.start_time
                    else None,
                    "end_time": flow_run.end_time.isoformat()
                    if flow_run.end_time
                    else None,
                    "duration": duration,
                    "parameters": flow_run.parameters,
                    "tags": flow_run.tags,
                    "deployment_id": str(flow_run.deployment_id)
                    if flow_run.deployment_id
                    else None,
                    "work_queue_name": flow_run.work_queue_name,
                    "work_pool_name": flow_run.work_pool_name,
                    "infrastructure_pid": flow_run.infrastructure_pid,
                    "parent_task_run_id": str(flow_run.parent_task_run_id)
                    if flow_run.parent_task_run_id
                    else None,
                },
                "error": None,
            }

            # Optionally fetch logs
            if include_logs:
                try:
                    log_filter = LogFilter(
                        flow_run_id=LogFilterFlowRunId(any_=[flow_run.id])
                    )
                    logs = await client.read_logs(
                        log_filter=log_filter,
                        sort=LogSort.TIMESTAMP_ASC,
                        limit=log_limit + 1,  # Get one extra to check if truncated
                    )

                    # Check if logs were truncated
                    truncated = len(logs) > log_limit
                    if truncated:
                        logs = logs[:log_limit]  # Trim to limit

                    # Format logs for readability
                    log_entries = []
                    for log in logs:
                        log_entries.append(
                            {
                                "timestamp": log.timestamp.isoformat()
                                if log.timestamp
                                else None,
                                "level": log.level,
                                "level_name": get_log_level_name(log.level),
                                "message": log.message,
                                "name": log.name,
                            }
                        )

                    result["logs"] = log_entries

                    # Add log summary if truncated
                    if truncated:
                        result["log_summary"] = {
                            "returned_logs": len(log_entries),
                            "truncated": True,
                            "limit": log_limit,
                        }
                except Exception as e:
                    result["logs"] = []
                    result["log_error"] = f"Could not fetch logs: {str(e)}"

            return result

        except Exception as e:
            return {
                "success": False,
                "flow_run": None,
                "error": str(e),
            }


async def get_flow_runs(
    filter: dict[str, Any] | None = None,
    limit: int = 50,
    workspace_id: UUID | None = None,
) -> FlowRunsResult:
    """Get flow runs with optional filters.

    Returns a list of flow runs matching the filters.
    To get a specific flow run by ID, use filter={"id": {"any_": ["<flow-run-id>"]}}

    Args:
        filter: JSON-like dict that gets converted to FlowRunFilter
        limit: Maximum number of flow runs to return
    """
    detail = is_detail_query(filter)

    async with get_prefect_client(workspace_id=workspace_id) as client:
        try:
            from prefect.client.schemas.filters import FlowRunFilter

            # Build filter from JSON if provided
            flow_run_filter = None
            if filter:
                flow_run_filter = FlowRunFilter.model_validate(filter, extra="forbid")

            # Fetch flow runs
            flow_runs = await client.read_flow_runs(
                flow_run_filter=flow_run_filter,
                limit=limit,
                sort=FlowRunSort.START_TIME_DESC,
            )
            truncated = False
            if len(flow_runs) == limit:
                extra = await client.read_flow_runs(
                    flow_run_filter=flow_run_filter,
                    limit=1,
                    offset=limit,
                    sort=FlowRunSort.START_TIME_DESC,
                )
                truncated = bool(extra)

            # Only batch fetch related objects in detail mode
            deployment_cache: dict[str, DeploymentDetail] = {}
            work_pool_cache: dict[str, Any] = {}

            if detail:
                # Collect unique deployment and work pool IDs
                deployment_ids = list(
                    {str(fr.deployment_id) for fr in flow_runs if fr.deployment_id}
                )
                work_pool_names = list(
                    {fr.work_pool_name for fr in flow_runs if fr.work_pool_name}
                )

                # Batch fetch deployments
                if deployment_ids:
                    from prefect_mcp_server._prefect_client.deployments import (
                        get_deployments,
                    )

                    result = await get_deployments(
                        filter={"id": {"any_": deployment_ids}},
                        workspace_id=workspace_id,
                    )

                    if result.get("success"):
                        for deployment in result["deployments"]:
                            deployment_cache[deployment["id"]] = deployment

                # Batch fetch work pools
                if work_pool_names:
                    import asyncio

                    from prefect_mcp_server._prefect_client.work_pools import (
                        get_work_pool,
                    )

                    tasks = [
                        get_work_pool(pool_name, workspace_id=workspace_id)
                        for pool_name in work_pool_names
                    ]
                    work_pool_results = await asyncio.gather(
                        *tasks, return_exceptions=True
                    )

                    for pool_name, result in zip(work_pool_names, work_pool_results):
                        if isinstance(result, dict) and result.get("success"):
                            work_pool_cache[pool_name] = result["work_pool"]

            # Format the flow runs
            flow_run_list: list[FlowRunDetail] = []
            for flow_run in flow_runs:
                # Get flow name from labels
                flow_name_from_labels = None
                if flow_run.labels:
                    flow_name = flow_run.labels.get("prefect.flow.name")
                    if flow_name is not None:
                        flow_name_from_labels = str(flow_name)

                # Calculate duration
                duration = None
                if flow_run.start_time and flow_run.end_time:
                    duration = (flow_run.end_time - flow_run.start_time).total_seconds()

                # Build flow run dict - compact by default
                run: FlowRunDetail = {
                    "id": str(flow_run.id),
                    "name": flow_run.name,
                    "flow_name": flow_name_from_labels,
                    "state_type": flow_run.state_type.value
                    if flow_run.state_type
                    else None,
                    "state_name": flow_run.state_name,
                    "state_message": flow_run.state.message if flow_run.state else None,
                    "created": flow_run.created.isoformat()
                    if flow_run.created
                    else None,
                    "updated": flow_run.updated.isoformat()
                    if flow_run.updated
                    else None,
                    "start_time": flow_run.start_time.isoformat()
                    if flow_run.start_time
                    else None,
                    "end_time": flow_run.end_time.isoformat()
                    if flow_run.end_time
                    else None,
                    "duration": duration,
                    "tags": flow_run.tags,
                    "deployment_id": str(flow_run.deployment_id)
                    if flow_run.deployment_id
                    else None,
                    "work_pool_name": flow_run.work_pool_name,
                    "work_queue_name": flow_run.work_queue_name,
                    "parent_task_run_id": str(flow_run.parent_task_run_id)
                    if flow_run.parent_task_run_id
                    else None,
                }

                # Add heavy fields only in detail mode
                if detail:
                    run["parameters"] = flow_run.parameters
                    run["infrastructure_pid"] = flow_run.infrastructure_pid

                    # Get inlined deployment and work pool info
                    deployment: DeploymentInfo | None = None
                    if flow_run.deployment_id:
                        full_deployment = deployment_cache.get(
                            str(flow_run.deployment_id)
                        )
                        if full_deployment:
                            deployment = {
                                "id": full_deployment["id"],
                                "name": full_deployment["name"],
                                "description": full_deployment["description"],
                                "flow_id": full_deployment["flow_id"],
                                "tags": full_deployment["tags"],
                                "paused": full_deployment["paused"],
                            }
                    run["deployment"] = deployment

                    work_pool: WorkPoolInfo | None = None
                    if flow_run.work_pool_name:
                        full_work_pool = work_pool_cache.get(flow_run.work_pool_name)
                        if full_work_pool:
                            work_pool = {
                                "id": full_work_pool["id"],
                                "name": full_work_pool["name"],
                                "type": full_work_pool["type"],
                                "status": full_work_pool["status"],
                                "is_paused": full_work_pool["is_paused"],
                            }
                    run["work_pool"] = work_pool

                flow_run_list.append(run)

            return {
                "success": True,
                "truncated": truncated,
                "detail": detail,
                "count": len(flow_run_list),
                "flow_runs": flow_run_list,
                "error": None,
            }

        except Exception as e:
            return {
                "success": False,
                "truncated": False,
                "count": 0,
                "flow_runs": [],
                "error": f"Failed to fetch flow runs: {str(e)}",
            }


async def get_flow_run_logs(
    flow_run_id: str,
    limit: int = 100,
    newest_first: bool = False,
    workspace_id: UUID | None = None,
) -> LogsResult:
    """Get only the logs for a flow run.

    Args:
        flow_run_id: The ID of the flow run
        limit: Maximum number of log entries to return
        newest_first: Return the latest entries, newest first

    Returns:
        LogsResult with just the logs, no flow run details
    """
    async with get_prefect_client(workspace_id=workspace_id) as client:
        try:
            try:
                parsed_id = UUID(flow_run_id)
            except ValueError as exc:
                raise ValueError(
                    "flow_run_id must be a UUID "
                    "(e.g. 068adce4-aeec-7e9b-8000-97b7feeb70fa); "
                    f"received {flow_run_id!r}"
                ) from exc

            # Fetch logs directly
            log_filter = LogFilter(flow_run_id=LogFilterFlowRunId(any_=[parsed_id]))

            sort = LogSort.TIMESTAMP_DESC if newest_first else LogSort.TIMESTAMP_ASC

            # New logs shift later pages when newest come first, so skip repeats.
            logs: dict[UUID, Log] = {}
            for offset in range(0, limit, LOG_PAGE_SIZE):
                page_size = min(limit - offset, LOG_PAGE_SIZE)
                page = await client.read_logs(
                    log_filter=log_filter,
                    limit=page_size,
                    offset=offset,
                    sort=sort,
                )
                logs.update((log.id, log) for log in page)
                if len(page) < page_size:
                    truncated = False
                    break
            else:
                truncated = True

            # Convert to LogEntry format
            log_entries: list[LogEntry] = []
            for log in logs.values():
                log_entries.append(
                    {
                        "timestamp": log.timestamp.isoformat()
                        if log.timestamp
                        else None,
                        "level": log.level,
                        "level_name": get_log_level_name(log.level),
                        "message": log.message,
                        "name": log.name,
                    }
                )

            return {
                "success": True,
                "flow_run_id": flow_run_id,
                "logs": log_entries,
                "truncated": truncated,
                "limit": limit,
                "error": None,
            }

        except Exception as e:
            return {
                "success": False,
                "flow_run_id": flow_run_id,
                "logs": [],
                "truncated": False,
                "limit": limit,
                "error": f"Failed to fetch logs: {str(e)}",
            }
