"""Read-only Cloud workspace connections."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

from fastmcp.exceptions import ToolError
from prefect.client.orchestration import PrefectClient

from prefect_mcp_server._prefect_client.client import get_prefect_client


@asynccontextmanager
async def cloud_workspace(workspace_id: UUID | None) -> AsyncGenerator[PrefectClient]:
    """Resolve consent first, then check the request's actual API target."""
    async with get_prefect_client(workspace_id=workspace_id) as client:
        parts = urlsplit(str(client.api_url)).path.rstrip("/").split("/")
        if len(parts) < 4 or parts[-4] != "accounts" or parts[-2] != "workspaces":
            raise ToolError("A Prefect Cloud workspace connection is required.")
        try:
            UUID(parts[-3])
            resolved_workspace = UUID(parts[-1])
        except ValueError:
            raise ToolError("Invalid Prefect Cloud workspace URL.") from None
        if workspace_id is not None and resolved_workspace != workspace_id:
            raise ToolError("The selected Cloud workspace does not match the request.")
        yield client
