"""Shared responses for workspace mutations."""

from typing import Any, Literal, NoReturn
from uuid import UUID

import logfire
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, HttpUrl


class WriteResult(BaseModel):
    """Return the affected object and a safe projection of its post-write state.

    Build the UI link from the request's workspace. Only include public fields
    from the persisted object in state, never the submitted request.
    """

    model_config = ConfigDict(extra="forbid")

    success: Literal[True] = True
    object_id: UUID
    state: dict[str, Any]
    ui_url: HttpUrl


def reject_write(kind: Literal["permission", "rule"], name: str) -> NoReturn:
    """Report a known permission or rule by name without logging the payload."""
    # MCP represents tool errors in a successful RPC response. Emit an explicit
    # error event so a rejected operation is visible to monitoring.
    logfire.error("Prefect rejected an MCP write", rejection_kind=kind)
    if kind == "permission":
        raise ToolError(f"Missing Prefect permission: {name}")
    raise ToolError(f"Prefect rejected the change under rule {name}")
