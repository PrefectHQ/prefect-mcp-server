"""Artifact reads for one Prefect workspace."""

from uuid import UUID

from prefect.client.schemas.filters import (
    ArtifactFilter,
    ArtifactFilterFlowRunId,
    ArtifactFilterId,
    ArtifactFilterKey,
    ArtifactFilterType,
)
from prefect.client.schemas.sorting import ArtifactSort

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server.types import ArtifactInfo, ArtifactsResult


async def get_artifacts(
    *,
    artifact_id: UUID | None,
    key: str | None,
    flow_run_id: UUID | None,
    artifact_type: str | None,
    limit: int,
    offset: int,
    workspace_id: UUID | None,
) -> ArtifactsResult:
    filters = ArtifactFilter()
    if artifact_id is not None:
        filters.id = ArtifactFilterId(any_=[artifact_id])
    if key is not None:
        filters.key = ArtifactFilterKey(any_=[key])
    if flow_run_id is not None:
        filters.flow_run_id = ArtifactFilterFlowRunId(any_=[flow_run_id])
    if artifact_type is not None:
        filters.type = ArtifactFilterType(any_=[artifact_type])

    async with get_prefect_client(workspace_id=workspace_id) as client:
        page = await client.read_artifacts(
            artifact_filter=filters,
            sort=ArtifactSort.CREATED_DESC,
            limit=limit + 1,
            offset=offset,
        )

    artifacts: list[ArtifactInfo] = []
    for item in page[:limit]:
        info: ArtifactInfo = {
            "id": str(item.id),
            "key": item.key,
            "type": item.type,
            "created": item.created.isoformat() if item.created else None,
            "flow_run_id": str(item.flow_run_id) if item.flow_run_id else None,
            "task_run_id": str(item.task_run_id) if item.task_run_id else None,
        }
        if artifact_id is not None:
            info["description"] = item.description
            info["data"] = item.data
        artifacts.append(info)

    return {
        "success": True,
        "artifacts": artifacts,
        "next_offset": offset + limit if len(page) > limit else None,
        "error": None,
    }
