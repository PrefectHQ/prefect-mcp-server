"""Read global concurrency limits in the selected workspace."""

from uuid import UUID

from prefect.exceptions import ObjectNotFound

from prefect_mcp_server._prefect_client.client import get_prefect_client
from prefect_mcp_server.types import GlobalConcurrencyLimitsResult


async def get_global_concurrency_limits(
    *,
    name: str | None,
    limit: int,
    offset: int,
    workspace_id: UUID | None,
) -> GlobalConcurrencyLimitsResult:
    async with get_prefect_client(workspace_id=workspace_id) as client:
        if name is None:
            page = await client.read_global_concurrency_limits(
                limit=limit + 1, offset=offset
            )
        elif offset:
            # Names are unique, so an exact match only appears on the first page.
            page = []
        else:
            try:
                page = [await client.read_global_concurrency_limit_by_name(name)]
            except ObjectNotFound:
                page = []

    return {
        "success": True,
        "limits": [
            {
                "id": str(item.id),
                "name": item.name,
                "limit": item.limit,
                "active": item.active,
                "active_slots": item.active_slots,
                "slot_decay_per_second": item.slot_decay_per_second,
                "over_limit": item.active and item.active_slots >= item.limit,
            }
            for item in page[:limit]
        ],
        "next_offset": offset + limit if len(page) > limit else None,
        "error": None,
    }
