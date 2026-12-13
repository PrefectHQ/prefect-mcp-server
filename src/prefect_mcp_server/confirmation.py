"""Interactive text entry for requests that require human confirmation."""

import asyncio
from http import HTTPStatus

from fastmcp import Context
from fastmcp.exceptions import ToolError
from fastmcp.server.elicitation import AcceptedElicitation
from mcp.shared.exceptions import McpError


class ClientConfirmationError(ToolError):
    """The client did not confirm. No write was submitted to Prefect."""


async def ask_client(ctx: Context, message: str) -> str:
    # Text entry avoids a pre-selected checkbox or a default boolean answer.
    try:
        result = await asyncio.wait_for(ctx.elicit(message, str), timeout=120)
    except (asyncio.TimeoutError, TimeoutError):
        outcome = "timed out"
    except McpError as exc:
        # The session can time out or refuse the form (for example when the
        # client has no elicitation handler). Neither is a Prefect rejection.
        outcome = (
            "timed out"
            if exc.error.code == HTTPStatus.REQUEST_TIMEOUT
            else "was unavailable"
        )
    else:
        if isinstance(result, AcceptedElicitation) and isinstance(result.data, str):
            return result.data
        if result.action == "decline":
            outcome = "declined"
        elif result.action == "cancel":
            outcome = "cancelled"
        else:
            outcome = "requires typed input"

    # Raise outside the handler to avoid attaching private protocol details.
    raise ClientConfirmationError(
        f"MCP client confirmation {outcome}. No write was submitted."
    )
