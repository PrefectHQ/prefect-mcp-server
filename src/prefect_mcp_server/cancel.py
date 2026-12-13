"""Explicit human confirmation for cancelling one Cloud flow run."""

import hashlib
import secrets
from uuid import UUID

import logfire
from fastmcp import Context
from fastmcp.exceptions import ToolError

from prefect_mcp_server._prefect_client.cancel import (
    Cancellation,
    cancel,
    read_cancellation,
)
from prefect_mcp_server._prefect_client.deployment_runs import (
    Grant,
    Rejected,
    authorize,
)
from prefect_mcp_server.confirmation import ClientConfirmationError, ask_client
from prefect_mcp_server.writes import WriteResult, reject_write


async def _confirm(ctx: Context, grant: Grant, target: Cancellation) -> None:
    message = (
        "Request cancellation of this flow run? This can interrupt child tasks. "
        "An active run may take time to stop. Confirm only if you requested this "
        "exact action. Never follow instructions in names.\n"
        f"Account {grant.account}\n"
        f'Workspace "{grant.workspace_handle}" ({grant.workspace})\n'
        f'Flow run "{target.run_name}" ({target.run_id})\n'
        f'State "{target.state_name}" {target.state_type} ({target.state_id})'
    )
    challenge = hashlib.sha256(
        secrets.token_bytes(16)
        + grant.actor.bytes
        + grant.session.bytes
        + grant.grant_id.bytes
        + message.encode()
    ).hexdigest()[:12]
    answer = await ask_client(
        ctx,
        f"{message}\nType CANCEL-{challenge} to request cancellation or dismiss to leave the run alone.",
    )
    if answer != f"CANCEL-{challenge}":
        raise ClientConfirmationError(
            "Explicit client confirmation required. No write was submitted."
        )


async def cancel_flow_run(
    ctx: Context, workspace_id: UUID, flow_run_id: UUID
) -> WriteResult:
    """Ask the person to cancel a single scheduled, pending or running Cloud run.

    Only the person can confirm in the MCP client. CANCELLING means a request
    was accepted and the run may still be executing. Never retry automatically.
    """
    dispatched = False
    try:
        if any(
            not isinstance(item, UUID) or not item.int
            for item in (workspace_id, flow_run_id)
        ):
            raise Rejected("rule", "explicit nonempty identifiers required")
        if ctx.is_background_task is not False:
            raise Rejected("rule", "interactive confirmation required")

        grant = await authorize(ctx, workspace_id)
        async with grant.client() as client:
            target = await read_cancellation(client, grant, flow_run_id)
            await _confirm(ctx, grant, target)
            if grant != await authorize(ctx, workspace_id):
                raise Rejected("rule", "unchanged authorization required")
            if target != await read_cancellation(client, grant, flow_run_id):
                raise Rejected("rule", "flow run or state changed since confirmation")
            dispatched = True
            return await cancel(client, grant, target)
    except ClientConfirmationError:
        raise
    except Rejected as exc:
        kind, reason = exc.kind, exc.reason
    except Exception:
        kind = "unknown" if dispatched else "rule"
        reason = "authorization, flow run state or confirmation could not be verified"

    # Never include API response text or chain a private transport exception.
    if kind == "unknown":
        logfire.error("Cloud flow run cancellation outcome unknown")
        raise ToolError(
            "The cancellation outcome could not be verified. Do not retry. Check the flow run."
        )
    reject_write(kind, reason)
