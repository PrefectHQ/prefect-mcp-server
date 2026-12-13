"""Workspace variable reads."""

from uuid import UUID

from prefect.client.schemas.filters import (
    VariableFilter,
    VariableFilterName,
    VariableFilterTags,
)
from prefect.client.schemas.objects import Variable

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server.types import VariableInfo, VariablesResult


async def get_variables(
    *,
    name: str | None,
    tag: str | None,
    limit: int,
    offset: int,
    workspace_id: UUID | None,
) -> VariablesResult:
    filters = VariableFilter()
    if name is not None:
        filters.name = VariableFilterName(any_=[name])
    if tag is not None:
        filters.tags = VariableFilterTags(all_=[tag])

    async with get_prefect_client(workspace_id=workspace_id) as client:
        # The SDK's read_variables only accepts a limit. Filter and page on the
        # server so a match beyond the first page is still reachable.
        response = await client.request(
            "POST",
            "/variables/filter",
            json={
                "variables": filters.model_dump(mode="json", exclude_unset=True),
                "limit": limit + 1,
                "offset": offset,
            },
        )
        response.raise_for_status()
        page = Variable.model_validate_list(response.json())

    variables: list[VariableInfo] = []
    for item in page[:limit]:
        info: VariableInfo = {"id": str(item.id), "name": item.name, "tags": item.tags}
        if name == item.name:
            info["value"] = item.value
        variables.append(info)
    return {
        "success": True,
        "variables": variables,
        "next_offset": offset + limit if len(page) > limit else None,
        "error": None,
    }
