"""Read direct user assignments from the selected Cloud workspace."""

import re
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastmcp.exceptions import ToolError

from prefect_mcp_server import cloud_oauth
from prefect_mcp_server._prefect_client.cloud_reads import cloud_workspace
from prefect_mcp_server.types import DirectWorkspaceMember, WorkspaceMembersResult


def _member(row: dict[str, Any], workspace: UUID) -> DirectWorkspaceMember:
    if UUID(row["workspace_id"]) != workspace:
        raise ValueError("Unexpected workspace")
    handle = row.get("handle")
    return {
        "user_id": str(UUID(row["user_id"])),
        "handle": handle
        if isinstance(handle, str) and re.fullmatch(r"[a-z0-9-]{1,50}", handle)
        else None,
        "workspace_role_id": str(UUID(row["workspace_role_id"])),
    }


async def get_workspace_members(
    *, workspace_id: UUID | None, limit: int, offset: int
) -> WorkspaceMembersResult:
    workspace = None
    try:
        # Hosted requests must never fall back to the server's local profile.
        has_token = bool(cloud_oauth.current_oauth_access_token())
        if cloud_oauth.settings.enabled and not has_token:
            raise ValueError("Missing OAuth token")
        if (
            not cloud_oauth.settings.enabled
            and workspace_id is None
            and (has_token or cloud_oauth.settings.auth_token_key is not None)
        ):
            raise ValueError("Implicit workspace selection requires Cloud OAuth mode")
        async with cloud_workspace(workspace_id) as client:
            # The client resolves implicit selections, including single grants.
            path = urlsplit(str(client.api_url)).path.rstrip("/")
            workspace = UUID(path.rsplit("/", 1)[-1])
            # Handles are unique. Look ahead one row to distinguish a full last
            # page from a page with more results, without a second request.
            response = await client.request(
                "POST",
                cast(Any, "/user_access/filter"),
                json={"sort": "HANDLE_ASC", "limit": limit + 1, "offset": offset},
            )
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list) or len(rows) > limit + 1:
                raise ValueError("Unexpected workspace membership page")
            members = [_member(row, workspace) for row in rows]
            return {
                "workspace_id": str(workspace),
                "direct_members": members[:limit],
                "indirect_access": "unknown",
                "next_offset": offset + limit if len(members) > limit else None,
            }
    except Exception as exc:
        # Client errors and malformed responses can contain private profile data.
        if workspace is None:
            error = (
                "Could not select an authorized Cloud workspace. "
                "For OAuth, supply a consented workspace_id."
            )
        elif isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403:
            error = (
                "Permission to see workspace users (see_workspace_users) is required."
            )
        else:
            error = "Cloud could not read direct workspace members."
    raise ToolError(error)
